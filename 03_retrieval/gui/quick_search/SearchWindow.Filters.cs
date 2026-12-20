using System.Collections.ObjectModel;
using System.Globalization;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;

namespace QuickSearch;

public partial class SearchWindow
{
    public sealed record FacetOption(string Value, int Count)
    {
        public string CountText => $"{Count} 会话";
    }

    private sealed record ActiveFieldToken(
        string Field,
        string TypedKey,
        bool Negated,
        string TypedValue,
        int TokenStart,
        int TokenEnd);

    public ObservableCollection<FacetOption> FilteredSuggestions { get; } = new();
    private FacetOption[] machineFacets = [];
    private FacetOption[] projectFacets = [];
    private bool facetsLoaded;
    private bool facetsLoading;
    private ActiveFieldToken? activeFieldToken;
    private (int Start, string Field)? dismissedPickerToken;
    private bool suppressPickerUpdate;
    private string? lastSyncedDateToken;

    private void InitializeFieldPickers()
    {
        DataObject.AddPastingHandler(DateStartBox, OnDateBoxPaste);
        DataObject.AddPastingHandler(DateEndBox, OnDateBoxPaste);
    }

    private async Task LoadFacetsAsync()
    {
        if (backend is null || closed || dismissing || facetsLoading)
            return;
        facetsLoading = true;
        try
        {
            var response = await backend.RequestAsync(new() { ["facets"] = true });
            if (closed || dismissing)
                return;
            machineFacets = ReadFacetList(response, "machines");
            projectFacets = ReadFacetList(response, "projects");
            facetsLoaded = true;
            if (SuggestPopup.Visibility == Visibility.Visible)
                UpdateFieldPicker();
        }
        catch (Exception) { }
        finally
        {
            facetsLoading = false;
        }
    }

    private static FacetOption[] ReadFacetList(JsonElement response, string property)
    {
        if (!response.TryGetProperty(property, out var arr) || arr.ValueKind != JsonValueKind.Array)
            return [];
        var list = new List<FacetOption>(arr.GetArrayLength());
        foreach (var item in arr.EnumerateArray())
        {
            if (item.ValueKind != JsonValueKind.Object)
                continue;
            var val = item.TryGetProperty("value", out var vp) ? vp.GetString() : null;
            if (string.IsNullOrWhiteSpace(val))
                continue;
            var count = item.TryGetProperty("count", out var cp) ? cp.GetInt32() : 0;
            list.Add(new FacetOption(val, count));
        }
        return [.. list];
    }

    private static string? CanonicalFieldAlias(string key) => key.ToLowerInvariant() switch
    {
        "machine" or "机器" => "machine",
        "project" or "项目" or "工程" => "project",
        "date" or "日期" => "date",
        _ => null,
    };

    private static ActiveFieldToken? DetectActiveFieldToken(string text, int caret)
    {
        if (string.IsNullOrEmpty(text) || caret < 0 || caret > text.Length)
            return null;
        var i = 0;
        var n = text.Length;
        while (i < n)
        {
            while (i < n && (char.IsWhiteSpace(text[i]) || text[i] is '&' or '|'))
                i++;
            if (i >= n)
                break;

            var tokenStart = i;
            var inQuotes = false;
            while (i < n)
            {
                var ch = text[i];
                if (ch == '"')
                {
                    if (inQuotes && i + 1 < n && text[i + 1] == '"')
                    {
                        i += 2;
                        continue;
                    }
                    inQuotes = !inQuotes;
                    i++;
                    continue;
                }
                if (!inQuotes && (char.IsWhiteSpace(ch) || ch is '&' or '|'))
                    break;
                i++;
            }
            var tokenEnd = i;
            if (caret < tokenStart || caret > tokenEnd)
                continue;

            var bodyStart = tokenStart;
            var negated = false;
            if (bodyStart < tokenEnd && text[bodyStart] == '!')
            {
                negated = true;
                bodyStart++;
            }
            var colonIdx = -1;
            for (var j = bodyStart; j < tokenEnd; j++)
            {
                var c = text[j];
                if (c == '"')
                    break;
                if (c is ':' or '：')
                {
                    colonIdx = j;
                    break;
                }
            }
            if (colonIdx <= bodyStart || caret <= colonIdx)
                return null;

            var rawKey = text[bodyStart..colonIdx];
            var field = CanonicalFieldAlias(rawKey);
            if (field is null)
                return null;

            var valRaw = text[(colonIdx + 1)..tokenEnd];
            if (valRaw.StartsWith('"'))
                valRaw = valRaw[1..];
            if (valRaw.EndsWith('"') && text[(colonIdx + 1)..tokenEnd].Length >= 2)
                valRaw = valRaw[..^1];
            valRaw = valRaw.Replace("\"\"", "\"");
            return new ActiveFieldToken(field, rawKey, negated, valRaw, tokenStart, tokenEnd);
        }
        return null;
    }

    private void CloseFieldPickers(bool rememberDismissed = false)
    {
        if (rememberDismissed && activeFieldToken is { } tok)
            dismissedPickerToken = (tok.TokenStart, tok.Field);
        SuggestPopup.Visibility = Visibility.Collapsed;
        DatePickerPopup.Visibility = Visibility.Collapsed;
    }

    private void UpdateFieldPicker()
    {
        if (suppressPickerUpdate || closed || dismissing || activePanel != ResultsPanel)
        {
            CloseFieldPickers();
            return;
        }
        var inPickerFocus = Query.IsKeyboardFocusWithin || DatePickerPopup.IsKeyboardFocusWithin || SuggestPopup.IsKeyboardFocusWithin;
        if (!inPickerFocus)
        {
            CloseFieldPickers();
            return;
        }

        // Keep date boxes open if the user is actively typing inside DateStartBox/DateEndBox
        if (DatePickerPopup.IsKeyboardFocusWithin && activeFieldToken?.Field == "date")
            return;

        var token = DetectActiveFieldToken(Query.Text, Query.CaretIndex);
        activeFieldToken = token;
        if (token is null)
        {
            dismissedPickerToken = null;
            lastSyncedDateToken = null;
            CloseFieldPickers();
            return;
        }

        if (dismissedPickerToken is { } d && (d.Start != token.TokenStart || d.Field != token.Field))
            dismissedPickerToken = null;
        if (dismissedPickerToken is not null)
        {
            CloseFieldPickers();
            return;
        }

        var anchorRect = Query.IsLoaded ? Query.GetRectFromCharacterIndex(token.TokenStart) : Rect.Empty;
        var hostLeft = 2.0;
        if (!anchorRect.IsEmpty && !double.IsNaN(anchorRect.Left) && SuggestPopup.Parent is UIElement parentEl)
        {
            var pt = Query.TranslatePoint(new Point(anchorRect.Left, 0), parentEl);
            if (!double.IsNaN(pt.X))
                hostLeft = pt.X;
        }
        var maxPanelWidth = SuggestPopup.Parent is FrameworkElement fe && fe.ActualWidth > 0 ? fe.ActualWidth : 730.0;

        if (token.Field is "machine" or "project")
        {
            DatePickerPopup.Visibility = Visibility.Collapsed;
            var left = Math.Clamp(hostLeft, 2.0, Math.Max(2.0, maxPanelWidth - 360.0));
            SuggestPopup.Margin = new Thickness(left, 2, 0, 0);

            var all = token.Field == "machine" ? machineFacets : projectFacets;
            var filter = token.TypedValue.Trim();
            IEnumerable<FacetOption> matches;
            if (string.IsNullOrEmpty(filter))
            {
                matches = all.Take(60);
            }
            else
            {
                var prefix = all.Where(o => o.Value.StartsWith(filter, StringComparison.OrdinalIgnoreCase));
                var contains = all.Where(o =>
                    !o.Value.StartsWith(filter, StringComparison.OrdinalIgnoreCase) &&
                    o.Value.Contains(filter, StringComparison.OrdinalIgnoreCase));
                matches = prefix.Concat(contains).Take(60);
            }

            FilteredSuggestions.Clear();
            foreach (var item in matches)
                FilteredSuggestions.Add(item);

            SuggestHeader.Text = token.Field == "machine"
                ? "选择机器（↑↓ 选定，Enter / 点击 填入）"
                : "选择工程根（按会话数排序 · ↑↓ 选定，Enter / 点击 填入）";
            if (!facetsLoaded)
            {
                SuggestEmpty.Text = "正在加载候选项…";
                SuggestEmpty.Visibility = Visibility.Visible;
                _ = LoadFacetsAsync();
            }
            else if (FilteredSuggestions.Count == 0)
            {
                SuggestEmpty.Text = "没有匹配的候选项";
                SuggestEmpty.Visibility = Visibility.Visible;
            }
            else
            {
                SuggestEmpty.Visibility = Visibility.Collapsed;
                SuggestList.SelectedIndex = 0;
                SuggestList.ScrollIntoView(FilteredSuggestions[0]);
            }
            SuggestPopup.Visibility = Visibility.Visible;
        }
        else if (token.Field == "date")
        {
            SuggestPopup.Visibility = Visibility.Collapsed;
            var left = Math.Clamp(hostLeft, 2.0, Math.Max(2.0, maxPanelWidth - 424.0));
            DatePickerPopup.Margin = new Thickness(left, 2, 0, 0);

            var reopening = DatePickerPopup.Visibility != Visibility.Visible || lastSyncedDateToken != token.TypedValue;
            if (reopening)
            {
                lastSyncedDateToken = token.TypedValue;
                SyncDateBoxesFromTypedValue(token.TypedValue);
            }
            UpdateDatePickerFeedback();
            DatePickerPopup.Visibility = Visibility.Visible;
        }
    }

    private void SyncDateBoxesFromTypedValue(string raw)
    {
        suppressPickerUpdate = true;
        try
        {
            var s = raw.Trim();
            var startVal = "";
            var endVal = "";
            if (!string.IsNullOrEmpty(s))
            {
                string? sep = s.Contains("..") ? ".." : (s.Contains("->") ? "->" : (s.Contains('~') ? "~" : null));
                if (sep is not null)
                {
                    var parts = s.Split(sep, 2);
                    startVal = NormalizeAtomToSixDigits(parts[0]);
                    var rhs = parts[1].Trim();
                    endVal = rhs.Equals("now", StringComparison.OrdinalIgnoreCase) || rhs == "至今"
                        ? ""
                        : NormalizeAtomToSixDigits(rhs);
                }
                else if (s.StartsWith(">="))
                {
                    startVal = NormalizeAtomToSixDigits(s[2..]);
                }
                else if (s.StartsWith("<="))
                {
                    endVal = NormalizeAtomToSixDigits(s[2..]);
                }
                else
                {
                    var single = NormalizeAtomToSixDigits(s);
                    if (!string.IsNullOrEmpty(single))
                    {
                        startVal = single;
                        endVal = single;
                    }
                }
            }
            DateStartBox.Text = startVal;
            DateEndBox.Text = endVal;
            UpdateDateBoxHints();
        }
        finally
        {
            suppressPickerUpdate = false;
        }
    }

    private static string NormalizeAtomToSixDigits(string atom)
    {
        var s = atom.Trim().Replace("/", "-");
        if (s.Length == 6 && s.All(char.IsDigit) && TryParseSixDigitDate(s, out _))
            return s;
        if (s.Length == 8 && s.All(char.IsDigit) &&
            DateTime.TryParseExact(s, "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var d8))
            return d8.ToString("yyMMdd");
        var parts = s.Split('-');
        if (parts.Length == 3 && parts.All(p => p.All(char.IsDigit)))
        {
            var yearStr = parts[0].Length == 4 ? parts[0] : (parts[0].Length == 2 ? "20" + parts[0] : null);
            if (yearStr is not null && int.TryParse(yearStr, out var y) &&
                int.TryParse(parts[1], out var m) && int.TryParse(parts[2], out var d))
            {
                try
                {
                    var dt = new DateTime(y, m, d);
                    return dt.ToString("yyMMdd");
                }
                catch (ArgumentOutOfRangeException) { }
            }
        }
        return "";
    }

    private static bool TryParseSixDigitDate(string digits, out DateTime value)
    {
        value = default;
        if (digits.Length != 6 || !digits.All(char.IsDigit))
            return false;
        return DateTime.TryParseExact("20" + digits, "yyyyMMdd", CultureInfo.InvariantCulture, DateTimeStyles.None, out value);
    }

    private void UpdateDateBoxHints()
    {
        DateStartHint.Visibility = DateStartBox.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
        DateEndHint.Visibility = DateEndBox.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private void UpdateDatePickerFeedback()
    {
        var s = DateStartBox.Text;
        var e = DateEndBox.Text;
        DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "CardMeta");

        if (s.Length == 0 && e.Length == 0)
        {
            DatePickerFeedback.Text = "输入开始和/或结束日期（如 261001 → 261128），仅填开始则查询至今";
            return;
        }
        if (s.Length > 0 && s.Length < 6)
        {
            DatePickerFeedback.Text = $"开始日期还差 {6 - s.Length} 位数字（格式 YYMMDD）";
            return;
        }
        DateTime startDt = default;
        if (s.Length == 6 && !TryParseSixDigitDate(s, out startDt))
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = $"开始日期 {s} 无效";
            return;
        }
        if (e.Length > 0 && e.Length < 6)
        {
            var lead = s.Length == 6 ? $"自 {startDt:yyyy-MM-dd} 起 · " : "";
            DatePickerFeedback.Text = $"{lead}结束日期还差 {6 - e.Length} 位数字（格式 YYMMDD）";
            return;
        }
        DateTime endDt = default;
        if (e.Length == 6 && !TryParseSixDigitDate(e, out endDt))
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = $"结束日期 {e} 无效";
            return;
        }
        if (s.Length == 6 && e.Length == 6 && startDt > endDt)
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = $"结束日期 {endDt:yyyy-MM-dd} 不能早于开始日期 {startDt:yyyy-MM-dd}";
            return;
        }

        if (s.Length == 6 && e.Length == 6)
        {
            DatePickerFeedback.Text = startDt == endDt
                ? $"将填入：仅 {startDt:yyyy-MM-dd}（按 Enter 确认）"
                : $"将填入：{startDt:yyyy-MM-dd} 至 {endDt:yyyy-MM-dd}（按 Enter 确认）";
        }
        else if (s.Length == 6)
        {
            DatePickerFeedback.Text = $"将填入：自 {startDt:yyyy-MM-dd} 至今（按 Enter 确认）";
        }
        else
        {
            DatePickerFeedback.Text = $"将填入：截止 {endDt:yyyy-MM-dd}（按 Enter 确认）";
        }
    }

    private bool HandleFieldPickerKey(KeyEventArgs e, bool editing)
    {
        if (DatePickerPopup.Visibility == Visibility.Visible && DatePickerPopup.IsKeyboardFocusWithin)
        {
            if (e.Key == Key.Escape)
            {
                e.Handled = true;
                CloseFieldPickers(rememberDismissed: true);
                Keyboard.Focus(Query);
            }
            return true;
        }

        if (SuggestPopup.Visibility == Visibility.Visible && editing)
        {
            var mod = Keyboard.Modifiers;
            if (mod == ModifierKeys.None && (e.Key == Key.Down || e.Key == Key.Up))
            {
                e.Handled = true;
                if (FilteredSuggestions.Count == 0)
                    return true;
                var delta = e.Key == Key.Down ? 1 : -1;
                var cur = SuggestList.SelectedIndex < 0 ? 0 : SuggestList.SelectedIndex;
                var next = Math.Clamp(cur + delta, 0, FilteredSuggestions.Count - 1);
                SuggestList.SelectedIndex = next;
                SuggestList.ScrollIntoView(FilteredSuggestions[next]);
                return true;
            }
            if (mod == ModifierKeys.None && (e.Key == Key.Enter || e.Key == Key.Tab) &&
                !e.IsRepeat && SuggestList.SelectedItem is FacetOption chosen)
            {
                e.Handled = true;
                CommitSuggestion(chosen);
                return true;
            }
            if (e.Key == Key.Escape)
            {
                e.Handled = true;
                CloseFieldPickers(rememberDismissed: true);
                return true;
            }
        }

        if (DatePickerPopup.Visibility == Visibility.Visible && editing)
        {
            if (Keyboard.Modifiers == ModifierKeys.None && e.Key == Key.Down)
            {
                e.Handled = true;
                Keyboard.Focus(DateStartBox);
                DateStartBox.SelectAll();
                return true;
            }
            if (e.Key == Key.Escape)
            {
                e.Handled = true;
                CloseFieldPickers(rememberDismissed: true);
                return true;
            }
        }
        return false;
    }

    private void CommitSuggestion(FacetOption option)
    {
        if (activeFieldToken is null)
            return;
        var val = option.Value;
        var needsQuotes = val.Any(ch => char.IsWhiteSpace(ch) || ch is '"' or '&' or '|');
        var formatted = needsQuotes ? "\"" + val.Replace("\"", "\"\"") + "\"" : val;
        ReplaceActiveFieldToken(formatted);
    }

    private void CommitDateValue(string dateSpec) => ReplaceActiveFieldToken(dateSpec);

    private void ReplaceActiveFieldToken(string newValue)
    {
        if (activeFieldToken is not { } tok)
            return;
        var prefix = (tok.Negated ? "!" : "") + tok.TypedKey + ":";
        var replacement = prefix + newValue;
        var text = Query.Text;
        var start = Math.Clamp(tok.TokenStart, 0, text.Length);
        var end = Math.Clamp(tok.TokenEnd, start, text.Length);
        var hasTrailingSpace = end < text.Length && char.IsWhiteSpace(text[end]);
        var insert = replacement + (hasTrailingSpace ? "" : " ");
        var nextCaret = start + replacement.Length + (hasTrailingSpace ? 1 : 1);

        suppressPickerUpdate = true;
        try
        {
            Query.Text = text[..start] + insert + text[end..];
            Query.CaretIndex = Math.Min(nextCaret, Query.Text.Length);
        }
        finally
        {
            suppressPickerUpdate = false;
        }
        dismissedPickerToken = null;
        activeFieldToken = null;
        lastSyncedDateToken = null;
        CloseFieldPickers();
        Keyboard.Focus(Query);
    }

    private void SuggestItemClicked(object sender, MouseButtonEventArgs e)
    {
        if (sender is ListBoxItem { DataContext: FacetOption option })
        {
            e.Handled = true;
            CommitSuggestion(option);
        }
    }

    private void DateDigitsPreviewInput(object sender, TextCompositionEventArgs e)
    {
        if (!e.Text.All(ch => ch is >= '0' and <= '9'))
            e.Handled = true;
    }

    private void OnDateBoxPaste(object sender, DataObjectPastingEventArgs e)
    {
        if (!e.SourceDataObject.GetDataPresent(DataFormats.UnicodeText))
        {
            e.CancelCommand();
            return;
        }
        var raw = (string)e.SourceDataObject.GetData(DataFormats.UnicodeText);
        var digits = new string(raw.Where(ch => ch is >= '0' and <= '9').Take(6).ToArray());
        if (digits.Length == 0)
        {
            e.CancelCommand();
            return;
        }
        e.CancelCommand();
        if (sender is TextBox box)
        {
            var avail = Math.Max(0, 6 - (box.Text.Length - box.SelectionLength));
            var clip = digits.Length > avail ? digits[..avail] : digits;
            box.SelectedText = clip;
            box.CaretIndex = Math.Min(box.Text.Length, box.CaretIndex + clip.Length);
        }
    }

    private void DateBoxTextChanged(object sender, TextChangedEventArgs e)
    {
        UpdateDateBoxHints();
        if (suppressPickerUpdate)
            return;
        UpdateDatePickerFeedback();
        if (ReferenceEquals(sender, DateStartBox) && DateStartBox.Text.Length == 6 &&
            TryParseSixDigitDate(DateStartBox.Text, out _))
        {
            Keyboard.Focus(DateEndBox);
            DateEndBox.SelectAll();
        }
    }

    private void DateBoxPreviewKeyDown(object sender, KeyEventArgs e)
    {
        var mod = Keyboard.Modifiers;
        if (e.Key == Key.Enter && mod == ModifierKeys.None)
        {
            e.Handled = true;
            ApplyDateRange();
            return;
        }
        if (e.Key == Key.Escape)
        {
            e.Handled = true;
            CloseFieldPickers(rememberDismissed: true);
            Keyboard.Focus(Query);
            return;
        }
        if (e.Key == Key.Up && mod == ModifierKeys.None)
        {
            e.Handled = true;
            Keyboard.Focus(Query);
            Query.CaretIndex = Query.Text.Length;
            return;
        }
        if (ReferenceEquals(sender, DateStartBox))
        {
            if ((e.Key == Key.Tab && mod == ModifierKeys.None) ||
                (e.Key == Key.Right && mod == ModifierKeys.None && DateStartBox.CaretIndex >= DateStartBox.Text.Length))
            {
                e.Handled = true;
                Keyboard.Focus(DateEndBox);
                DateEndBox.SelectAll();
            }
        }
        else if (ReferenceEquals(sender, DateEndBox))
        {
            if (e.Key == Key.Tab && mod == ModifierKeys.Shift)
            {
                e.Handled = true;
                Keyboard.Focus(DateStartBox);
                DateStartBox.SelectAll();
            }
            else if (e.Key == Key.Back && mod == ModifierKeys.None &&
                     DateEndBox.CaretIndex == 0 && DateEndBox.SelectionLength == 0)
            {
                e.Handled = true;
                Keyboard.Focus(DateStartBox);
                DateStartBox.CaretIndex = DateStartBox.Text.Length;
            }
            else if (e.Key == Key.Left && mod == ModifierKeys.None && DateEndBox.CaretIndex == 0)
            {
                e.Handled = true;
                Keyboard.Focus(DateStartBox);
                DateStartBox.CaretIndex = DateStartBox.Text.Length;
            }
        }
    }

    private void ApplyDatePickerClick(object sender, RoutedEventArgs e) => ApplyDateRange();

    private void ApplyDateRange()
    {
        var s = DateStartBox.Text.Trim();
        var end = DateEndBox.Text.Trim();
        if (s.Length == 0 && end.Length == 0)
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = "请至少输入开始或结束日期（6 位 YYMMDD）";
            return;
        }
        DateTime startDt = default;
        if (s.Length > 0 && !TryParseSixDigitDate(s, out startDt))
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = $"开始日期 {s} 格式无效（需 6 位 YYMMDD）";
            Keyboard.Focus(DateStartBox);
            DateStartBox.SelectAll();
            return;
        }
        DateTime endDt = default;
        if (end.Length > 0 && !TryParseSixDigitDate(end, out endDt))
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = $"结束日期 {end} 格式无效（需 6 位 YYMMDD）";
            Keyboard.Focus(DateEndBox);
            DateEndBox.SelectAll();
            return;
        }
        if (s.Length == 6 && end.Length == 6 && startDt > endDt)
        {
            DatePickerFeedback.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            DatePickerFeedback.Text = "结束日期不能早于开始日期";
            Keyboard.Focus(DateEndBox);
            DateEndBox.SelectAll();
            return;
        }

        var spec = (s.Length == 6, end.Length == 6) switch
        {
            (true, true) when startDt == endDt => $"{startDt:yy-MM-dd}",
            (true, true) => $"{startDt:yy-MM-dd}..{endDt:yy-MM-dd}",
            (true, false) => $"{startDt:yy-MM-dd}->now",
            (false, true) => $"..{endDt:yy-MM-dd}",
            _ => "",
        };
        if (!string.IsNullOrEmpty(spec))
            CommitDateValue(spec);
    }

    private void DatePresetClicked(object sender, RoutedEventArgs e)
    {
        if (sender is not Button { Tag: string tag })
            return;
        var spec = tag switch
        {
            "month" => $"{DateTime.Today:yyyy-MM}",
            _ => tag,
        };
        CommitDateValue(spec);
    }

    private static bool IsDescendantOf(DependencyObject? node, DependencyObject ancestor)
    {
        while (node is not null)
        {
            if (ReferenceEquals(node, ancestor))
                return true;
            node = VisualTreeHelper.GetParent(node);
        }
        return false;
    }
}
