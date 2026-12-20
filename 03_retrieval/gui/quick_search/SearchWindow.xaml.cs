using System.Collections.ObjectModel;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;

namespace QuickSearch;

public partial class SearchWindow : Window, INotifyPropertyChanged
{
    private const int PageSize = 40;
    private const long DoubleUpTapMs = 280;
    private readonly string script;
    private readonly string themePath;
    private readonly string[] args;
    private readonly long? launchMs;
    private readonly Task<SearchBackend>? pendingBackend;
    private readonly DispatcherTimer debounce;
    private readonly DispatcherTimer inlineHintTimer;
    private long lastUpTapTicks;
    private long? uiCtorMs;
    private long? uiLoadedMs;
    private bool firstFetchSent;
    private SearchBackend? backend;
    private bool myMessages = true;
    private bool lightTheme;
    private bool more;
    private bool fetching;
    private bool refreshPending;
    private bool resetScroll = true;
    private bool refreshing = true;
    private double refreshFraction;
    private string refreshTooltip = "正在刷新对话";
    private bool spinning;
    private bool copying;
    private bool dismissing;
    private bool dismissalComplete;
    private bool closed;
    private string? searchError;
    private string? archiveError;
    private int generation;
    private bool? fullHistoryOverride;
    private bool fullHistoryLoaded;
    private bool mainIndexStale;
    private long? mainIndexUpdatedAtMs;
    private long? earliestHistoryMs;
    private readonly List<MessageHit> recentHits = [];
    private readonly List<MessageHit> extraRecentHits = [];
    private readonly List<MessageHit> archiveHits = [];
    private readonly List<MessageHit> extraArchiveHits = [];
    private CancellationTokenSource? extraRecentCancellation;
    private bool extraRecentStarted;
    private bool extraRecentMore;
    private CancellationTokenSource? archiveCancellation;
    private bool archiveFetchingExtra;
    private bool archiveStarted;
    private bool archiveMore;
    private long archiveBefore = long.MaxValue;
    private string? archiveCursor;
    private bool extraArchiveStarted;
    private bool extraArchiveMore;
    private long extraArchiveBefore = long.MaxValue;
    private string? extraArchiveCursor;
    private ActiveDateFilter? activeDateFilter;

    public sealed record FilterBadge(string Label, bool IsNegated);
    private sealed record ActiveDateFilter(string Label, string Detail, bool NeedsArchive);

    public ObservableCollection<MessageHit> Hits { get; } = new();
    public ObservableCollection<FilterBadge> ActiveFilterBadges { get; } = new();
    public Visibility Placeholder => Query.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
    public bool IsRefreshing => refreshing;
    public event PropertyChangedEventHandler? PropertyChanged;

    private bool HasActiveDateFilter => activeDateFilter is not null || HasDateFilterPrefix(Query.Text);
    private bool IsFullHistoryMode => fullHistoryOverride ?? (answerSettings.SearchDays == 0);
    private int EffectiveBaseDays => answerSettings.SearchDays > 0 ? answerSettings.SearchDays : 30;
    private bool IsArchiveSearching => archiveCancellation is not null || extraRecentCancellation is not null;
    private bool IsRecentAtBottom => !HasActiveDateFilter && IsFullHistoryMode && !string.IsNullOrWhiteSpace(Query.Text);
    private bool HasOlderSectionMore => answerSettings.SearchDays > 30 ? extraArchiveMore : (extraRecentMore || archiveMore);
    private int OlderSectionHitCount => answerSettings.SearchDays > 30 ? extraArchiveHits.Count : (extraRecentHits.Count + archiveHits.Count);

    internal SearchWindow(string script, string[] args, long? launchMs = null, Task<SearchBackend>? pendingBackend = null)
    {
        this.script = script;
        this.args = args;
        this.launchMs = launchMs;
        this.pendingBackend = pendingBackend;
        themePath = Path.Combine(Path.GetDirectoryName(script)!, "data", "quick-search-theme.txt");
        InitializeComponent();
        DataContext = this;
        RestoreTheme();
        InitializeAnswers();
        InitializeFieldPickers();
        UpdateIndicatorState();
        if (launchMs is { } ctorTs)
            uiCtorMs = Math.Max(0, DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - ctorTs);
        Query.GotKeyboardFocus += (_, _) =>
        {
            lastUpTapTicks = 0;
            Results.SelectedIndex = -1;
            ScheduleInlineHint(immediateReset: true);
            UpdateFieldPicker();
        };
        Query.LostKeyboardFocus += (_, e) =>
        {
            HideInlineHint();
            if (e.NewFocus is not DependencyObject next ||
                (!IsDescendantOf(next, DatePickerPopup) && !IsDescendantOf(next, SuggestPopup)))
                CloseFieldPickers();
        };
        DatePickerPopup.LostKeyboardFocus += (_, e) =>
        {
            if (e.NewFocus is not DependencyObject next ||
                (!IsDescendantOf(next, Query) && !IsDescendantOf(next, DatePickerPopup)))
                CloseFieldPickers();
        };
        Query.SelectionChanged += (_, _) =>
        {
            RepositionOrHideInlineHint();
            UpdateFieldPicker();
        };
        debounce = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(90) };
        debounce.Tick += async (_, _) =>
        {
            debounce.Stop();
            await FetchAsync(append: false);
        };
        inlineHintTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(420) };
        inlineHintTimer.Tick += (_, _) =>
        {
            inlineHintTimer.Stop();
            ShowInlineHint();
        };
        Loaded += StartSearch;
        Closed += (_, _) =>
        {
            closed = true;
            CancelAnswerOperations();
            CancelConversationOperations();
            ResetArchiveSearch();
            debounce.Stop();
            inlineHintTimer.Stop();
            if (backend is not null)
                backend.Dispose();
            else if (pendingBackend is not null)
                _ = pendingBackend.ContinueWith(
                    task => { if (task.IsCompletedSuccessfully) task.Result.Dispose(); },
                    TaskScheduler.Default);
        };
    }

    private void RestoreTheme()
    {
        try
        {
            if (File.Exists(themePath) && File.ReadAllText(themePath).Trim() == "light")
                ApplyTheme(true);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private void ApplyTheme(bool light)
    {
        var palette = light ? "Light" : "Dark";
        Resources.MergedDictionaries[0] = new ResourceDictionary
        {
            Source = new Uri($"/airecall;component/Themes/{palette}.xaml", UriKind.Relative),
        };
        lightTheme = light;
        var label = light ? "切换为深色" : "切换为浅色";
        ThemeButton.Content = light ? "☾" : "☀";
        ThemeButton.ToolTip = label;
        AutomationProperties.SetName(ThemeButton, label);
    }

    private void ToggleTheme(object sender, RoutedEventArgs e)
    {
        ApplyTheme(!lightTheme);
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(themePath)!);
            File.WriteAllText(themePath, lightTheme ? "light" : "dark");
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            ShowStatus("主题偏好未保存");
        }
        if (Results.SelectedItem is null)
            Query.Focus();
        else
            Results.Focus();
    }

    private async void StartSearch(object sender, RoutedEventArgs e)
    {
        Activate();
        Keyboard.Focus(Query);
        if (launchMs is { } loadedTs)
            uiLoadedMs = Math.Max(0, DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - loadedTs);
        try
        {
            var started = await (pendingBackend ?? Task.Run(() => new SearchBackend(script, args, launchMs)));
            if (closed || dismissing)
            {
                started.Dispose();
                return;
            }
            backend = started;
            backend.Status += message => Dispatcher.InvokeAsync(() => RefreshStatus(message));
            backend.Disconnected += () => Dispatcher.InvokeAsync(() =>
            {
                if (!closed && !dismissing)
                {
                    FinishRefresh();
                    ShowStatus("搜索进程已退出");
                }
            });
            _ = backend.ReadAsync();
            await FetchAsync(append: false);
        }
        catch (Exception error)
        {
            FinishRefresh();
            ShowStatus("无法打开搜索 · " + error.Message);
        }
    }

    private void RefreshStatus(JsonElement message)
    {
        if (closed || dismissing)
            return;
        switch (message.GetProperty("event").GetString())
        {
            case "progress":
                ApplyRefreshProgress(message);
                break;
            case "updated":
                QueueSearch(inputChanged: false);
                _ = LoadFacetsAsync();
                break;
            case "finished":
                var failures = message.GetProperty("errors").EnumerateArray().Select(item => item.GetString()).ToArray();
                _ = LoadFacetsAsync();
                if (failures.Length == 0)
                {
                    QueueSearch(inputChanged: false);
                    _ = ShowRefreshCompleteAsync();
                }
                else
                {
                    FinishRefresh();
                    ShowStatus($"部分来源更新失败 · {string.Join("、", failures)}");
                }
                break;
            case "busy":
                FinishRefresh();
                ShowStatus("已有更新任务正在运行");
                break;
            case "failed":
                FinishRefresh();
                ShowStatus("更新失败 · " + message.GetProperty("detail").GetString());
                break;
        }
    }

    private void ApplyRefreshProgress(JsonElement message)
    {
        DrawRefreshProgress(Math.Max(refreshFraction, message.GetProperty("fraction").GetDouble()));
        var text = message.GetProperty("phase").GetString() == "index"
            ? $"正在索引归档 · {message.GetProperty("done").GetInt32()}/{message.GetProperty("total").GetInt32()}"
            : $"正在采集 · {string.Join("、", message.GetProperty("pending").EnumerateArray()
                .Select(item => item.GetString()))}";
        SetProgressLabel($"{text} · {Math.Floor(refreshFraction * 100):0}%");
    }

    private void DrawRefreshProgress(double fraction)
    {
        refreshFraction = Math.Clamp(fraction, 0, 1);
        if (!IsArchiveSearching)
            SetArcFraction(refreshFraction);
    }

    private void SetArcFraction(double fraction)
    {
        const double center = 9;
        const double radius = 8;
        var clamped = Math.Clamp(fraction, 0, 1);
        if (clamped >= 1)
        {
            ProgressArc.Data = new EllipseGeometry(new Point(center, center), radius, radius);
        }
        else if (clamped > 0)
        {
            var end = clamped * Math.Tau;
            var path = new StreamGeometry();
            using (var context = path.Open())
            {
                context.BeginFigure(new Point(center, center - radius), isFilled: false, isClosed: false);
                context.ArcTo(new Point(center + Math.Sin(end) * radius, center - Math.Cos(end) * radius),
                    new Size(radius, radius), 0, clamped > 0.5, SweepDirection.Clockwise,
                    isStroked: true, isSmoothJoin: true);
            }
            path.Freeze();
            ProgressArc.Data = path;
        }
        else
        {
            ProgressArc.Data = null;
        }
    }

    private void StartSearchSpin()
    {
        if (spinning)
            return;
        spinning = true;
        SetArcFraction(0.72);
        if (SystemParameters.ClientAreaAnimation)
        {
            ProgressSpin.BeginAnimation(RotateTransform.AngleProperty,
                new DoubleAnimation(0, 360, TimeSpan.FromMilliseconds(900))
                {
                    RepeatBehavior = RepeatBehavior.Forever,
                });
        }
    }

    private void StopSearchSpin()
    {
        if (!spinning)
            return;
        spinning = false;
        ProgressSpin.BeginAnimation(RotateTransform.AngleProperty, null);
        ProgressSpin.Angle = 0;
        SetArcFraction(refreshFraction);
    }

    private void UpdateIndicatorState()
    {
        if (IsArchiveSearching)
        {
            RefreshIndicator.Visibility = Visibility.Visible;
            ProgressRing.Visibility = Visibility.Visible;
            ExpiredIcon.Visibility = Visibility.Collapsed;
            RefreshLabel.Text = "搜索中";
            RefreshLabel.SetResourceReference(TextBlock.ForegroundProperty, "ScopeText");
            StartSearchSpin();
            const string tip = "正在搜索全部历史…";
            RefreshIndicator.ToolTip = tip;
            AutomationProperties.SetName(RefreshIndicator, tip);
        }
        else if (refreshing)
        {
            StopSearchSpin();
            SetArcFraction(refreshFraction);
            RefreshIndicator.Visibility = Visibility.Visible;
            ProgressRing.Visibility = Visibility.Visible;
            ExpiredIcon.Visibility = Visibility.Collapsed;
            RefreshLabel.Text = "刷新中";
            RefreshLabel.SetResourceReference(TextBlock.ForegroundProperty, "ScopeText");
            RefreshIndicator.ToolTip = refreshTooltip;
            AutomationProperties.SetName(RefreshIndicator, refreshTooltip);
        }
        else if (mainIndexStale)
        {
            StopSearchSpin();
            RefreshIndicator.Visibility = Visibility.Visible;
            ProgressRing.Visibility = Visibility.Collapsed;
            ExpiredIcon.Visibility = Visibility.Visible;
            RefreshLabel.Text = "已过期";
            RefreshLabel.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
            var tip = mainIndexUpdatedAtMs is { } ms
                ? $"主库最后一次更新时间 {DateTimeOffset.FromUnixTimeMilliseconds(ms).ToLocalTime():yyyy-MM-dd HH:mm}，可能搜索不到30天外内容"
                : "本机尚未建立全库主索引，可能搜索不到30天外内容";
            RefreshIndicator.ToolTip = tip;
            AutomationProperties.SetName(RefreshIndicator, tip);
        }
        else
        {
            StopSearchSpin();
            RefreshIndicator.Visibility = Visibility.Collapsed;
        }
    }

    private string FormatTimeRangeText()
    {
        if (IsFullHistoryMode)
        {
            if (earliestHistoryMs is { } ms && ms > 0)
                return $"{DateTimeOffset.FromUnixTimeMilliseconds(ms).ToLocalTime():yy/MM}->now";
            return "全部历史";
        }
        var days = EffectiveBaseDays;
        return days > 365
            ? $"{DateTimeOffset.Now.AddDays(-days):yy/MM}->now"
            : $"近{days}天";
    }

    private static bool HasDateFilterPrefix(string text)
    {
        var inQuotes = false;
        for (var i = 0; i < text.Length; i++)
        {
            var ch = text[i];
            if (ch == '"')
            {
                if (inQuotes && i + 1 < text.Length && text[i + 1] == '"')
                    i++;
                else
                    inQuotes = !inQuotes;
                continue;
            }
            if (inQuotes)
                continue;
            var atBoundary = i == 0 || char.IsWhiteSpace(text[i - 1]) || text[i - 1] is '&' or '|';
            if (!atBoundary)
                continue;
            var start = ch == '!' ? i + 1 : i;
            var rem = text.AsSpan(start);
            if (rem.StartsWith("date:", StringComparison.OrdinalIgnoreCase) ||
                rem.StartsWith("date：", StringComparison.OrdinalIgnoreCase) ||
                rem.StartsWith("日期:", StringComparison.Ordinal) ||
                rem.StartsWith("日期：", StringComparison.Ordinal))
                return true;
        }
        return false;
    }

    private void SyncFilterBadges(IReadOnlyList<FilterBadge> next)
    {
        if (ActiveFilterBadges.Count == next.Count && ActiveFilterBadges.SequenceEqual(next))
            return;
        ActiveFilterBadges.Clear();
        foreach (var item in next)
            ActiveFilterBadges.Add(item);
    }

    private void ApplyQueryMeta(JsonElement response)
    {
        if (response.TryGetProperty("queryMeta", out var meta) && meta.ValueKind == JsonValueKind.Object)
        {
            if (meta.TryGetProperty("date", out var dProp) && dProp.ValueKind == JsonValueKind.Object)
            {
                activeDateFilter = new ActiveDateFilter(
                    dProp.GetProperty("label").GetString() ?? string.Empty,
                    dProp.GetProperty("detail").GetString() ?? string.Empty,
                    dProp.TryGetProperty("needsArchive", out var na) && na.ValueKind == JsonValueKind.True);
            }
            else
            {
                activeDateFilter = null;
            }

            var nextFilters = new List<FilterBadge>();
            if (meta.TryGetProperty("filters", out var fProp) && fProp.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in fProp.EnumerateArray())
                {
                    var label = item.TryGetProperty("label", out var lp) ? lp.GetString() : null;
                    if (string.IsNullOrEmpty(label))
                        continue;
                    var negated = item.TryGetProperty("negated", out var np) && np.ValueKind == JsonValueKind.True;
                    nextFilters.Add(new FilterBadge(label, negated));
                }
            }
            SyncFilterBadges(nextFilters);
        }
        else
        {
            activeDateFilter = null;
            SyncFilterBadges([]);
        }
        UpdateTimeRangeBadge();
    }

    private void UpdateTimeRangeBadge()
    {
        if (activeDateFilter is { } df)
        {
            TimeRangeText.Text = df.Label;
            TimeRangeBadge.SetResourceReference(Border.BorderBrushProperty, "WarningAccent");
            TimeRangeBadge.ToolTip = $"已由 date: 指定时间范围（{df.Detail}），Tab 切换暂不生效";
            AutomationProperties.SetName(TimeRangeBadge, $"搜索时间范围 {TimeRangeText.Text}");
            return;
        }
        if (HasDateFilterPrefix(Query.Text))
        {
            TimeRangeText.Text = "日期筛选…";
            TimeRangeBadge.SetResourceReference(Border.BorderBrushProperty, "WarningAccent");
            TimeRangeBadge.ToolTip = "正在使用 date: 时间筛选，Tab 切换暂不生效";
            AutomationProperties.SetName(TimeRangeBadge, $"搜索时间范围 {TimeRangeText.Text}");
            return;
        }
        TimeRangeText.Text = FormatTimeRangeText();
        TimeRangeBadge.SetResourceReference(Border.BorderBrushProperty, IsFullHistoryMode ? "Accent" : "ScopeOutline");
        var detail = IsFullHistoryMode
            ? (earliestHistoryMs is { } ms && ms > 0
                ? $"当前搜索时间范围：全部历史（自 {DateTimeOffset.FromUnixTimeMilliseconds(ms).ToLocalTime():yyyy-MM-dd} 至今）"
                : "当前搜索时间范围：全部历史")
            : $"当前搜索时间范围：最近 {EffectiveBaseDays} 天（自 {DateTimeOffset.Now.AddDays(-EffectiveBaseDays):yyyy-MM-dd} 至今）";
        TimeRangeBadge.ToolTip = detail;
        AutomationProperties.SetName(TimeRangeBadge, $"搜索时间范围 {TimeRangeText.Text}");
    }

    private void CaptureEarliestTs(JsonElement response)
    {
        if (response.TryGetProperty("earliestTs", out var prop) && prop.ValueKind == JsonValueKind.Number)
        {
            var value = prop.GetInt64();
            if (value > 0 && earliestHistoryMs != value)
            {
                earliestHistoryMs = value;
                UpdateTimeRangeBadge();
            }
        }
    }

    private void SetProgressLabel(string label)
    {
        refreshTooltip = label;
        UpdateIndicatorState();
    }

    private async Task ShowRefreshCompleteAsync()
    {
        DrawRefreshProgress(1);
        SetProgressLabel("索引完成 · 100%");
        await Task.Delay(300);
        if (!closed && !dismissing)
            FinishRefresh();
    }

    private void FinishRefresh()
    {
        refreshing = false;
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(IsRefreshing)));
        UpdateIndicatorState();
        UpdateEmpty();
    }

    private void ShowStatus(string text)
    {
        Status.Text = text;
        StatusPanel.Visibility = Visibility.Visible;
    }

    private void UpdateEmpty()
    {
        var pending = IsArchiveSearching;
        string emptyText;
        if (searchError is not null || archiveError is not null)
            emptyText = searchError ?? archiveError!;
        else if (pending)
            emptyText = "正在查询更早的记录…";
        else if (string.IsNullOrWhiteSpace(Query.Text))
            emptyText = "暂无近期消息";
        else if (!IsFullHistoryMode && !HasActiveDateFilter)
            emptyText = $"近{EffectiveBaseDays}天内没有匹配的消息 · 按 Tab 搜索全部历史";
        else
            emptyText = "没有匹配的消息";
        Empty.Text = emptyText;
        EmptyPanel.Visibility = Hits.Count == 0 && (pending || archiveError is not null || searchError is not null || !refreshing)
            ? Visibility.Visible : Visibility.Collapsed;
    }

    private string? ComputeInlineHintText()
    {
        if (closed || dismissing || activePanel != ResultsPanel || !Query.IsKeyboardFocusWithin ||
            string.IsNullOrWhiteSpace(Query.Text) || IsArchiveSearching || HasActiveDateFilter)
            return null;
        if (IsFullHistoryMode)
            return fullHistoryLoaded ? "已经加载全部历史" : null;
        return "Tab 加载全部历史";
    }

    private void HideInlineHint()
    {
        inlineHintTimer.Stop();
        InlineHistoryHint.BeginAnimation(OpacityProperty, null);
        InlineHistoryHint.Opacity = 0;
        InlineHistoryHint.Visibility = Visibility.Collapsed;
    }

    private void ScheduleInlineHint(bool immediateReset)
    {
        inlineHintTimer.Stop();
        if (immediateReset)
            HideInlineHint();
        if (ComputeInlineHintText() is not null && !closed && !dismissing)
            inlineHintTimer.Start();
    }

    private void ShowInlineHint()
    {
        var text = ComputeInlineHintText();
        if (text is null || !Query.IsLoaded)
        {
            HideInlineHint();
            return;
        }
        var rect = Query.GetRectFromCharacterIndex(Query.Text.Length, trailingEdge: true);
        var left = rect.Right + 10;
        var available = Query.ActualWidth - left - 6;
        if (rect.IsEmpty || double.IsNaN(left) || left < 0 || available < 72)
        {
            HideInlineHint();
            return;
        }
        InlineHistoryHint.Text = text;
        InlineHistoryHint.Margin = new Thickness(left, 1, 10, 0);
        InlineHistoryHint.Visibility = Visibility.Visible;
        if (SystemParameters.ClientAreaAnimation)
        {
            InlineHistoryHint.BeginAnimation(OpacityProperty,
                new DoubleAnimation(0, 0.82, TimeSpan.FromMilliseconds(220))
                {
                    EasingFunction = new QuadraticEase { EasingMode = EasingMode.EaseOut },
                });
        }
        else
        {
            InlineHistoryHint.BeginAnimation(OpacityProperty, null);
            InlineHistoryHint.Opacity = 0.82;
        }
    }

    private void RepositionOrHideInlineHint()
    {
        if (InlineHistoryHint.Visibility != Visibility.Visible)
            return;
        if (ComputeInlineHintText() is null || !Query.IsLoaded)
        {
            HideInlineHint();
            return;
        }
        var rect = Query.GetRectFromCharacterIndex(Query.Text.Length, trailingEdge: true);
        var left = rect.Right + 10;
        var available = Query.ActualWidth - left - 6;
        if (rect.IsEmpty || double.IsNaN(left) || left < 0 || available < 72)
        {
            HideInlineHint();
            return;
        }
        InlineHistoryHint.Margin = new Thickness(left, 1, 10, 0);
    }

    private async Task FetchAsync(bool append)
    {
        if (backend is null || closed || dismissing)
            return;
        if (append)
        {
            if (IsRecentAtBottom)
            {
                if (answerSettings.SearchDays > 30)
                {
                    if (extraArchiveMore)
                    {
                        await FetchArchiveAsync(extraOnly: true);
                        return;
                    }
                    if (!more)
                    {
                        if (archiveMore)
                            await FetchArchiveAsync(extraOnly: false);
                        return;
                    }
                }
                else
                {
                    if (extraRecentMore)
                    {
                        await FetchExtraRecentAsync(append: true);
                        return;
                    }
                    if (archiveMore)
                    {
                        await FetchArchiveAsync(extraOnly: false);
                        return;
                    }
                    if (!more)
                        return;
                }
            }
            else if (!more)
            {
                if (extraRecentMore)
                    await FetchExtraRecentAsync(append: true);
                else if (archiveMore)
                    await FetchArchiveAsync(extraOnly: false);
                else if (extraArchiveMore)
                    await FetchArchiveAsync(extraOnly: true);
                return;
            }
        }
        if (fetching)
        {
            refreshPending |= !append;
            return;
        }
        var requestGeneration = generation;
        var replacePage = resetScroll;
        fetching = true;
        try
        {
            var payload = new Dictionary<string, object>
            {
                ["query"] = Query.Text, ["role"] = myMessages ? "user" : "assistant",
                ["days"] = EffectiveBaseDays,
                ["offset"] = append ? recentHits.Count : 0,
                ["limit"] = append || replacePage ? PageSize : Math.Max(PageSize, recentHits.Count),
            };
            if (!firstFetchSent)
            {
                firstFetchSent = true;
                if (uiCtorMs is { } ctorMs)
                    payload["ui_ctor_ms"] = ctorMs;
                if (uiLoadedMs is { } loadedMs)
                    payload["ui_loaded_ms"] = loadedMs;
            }
            var response = await backend.RequestAsync(payload);
            if (requestGeneration != generation || closed || dismissing)
                return;
            CaptureEarliestTs(response);
            ApplyQueryMeta(response);
            var snapshot = response.GetProperty("hits").EnumerateArray().Select(MessageHit.Read).ToArray();
            if (!append)
                recentHits.Clear();
            var keys = recentHits.Select(hit => hit.Key).ToHashSet();
            recentHits.AddRange(snapshot.Where(hit => keys.Add(hit.Key)));
            ApplySearchPages(replacePage);
            resetScroll = false;
            more = response.GetProperty("more").GetBoolean();
            searchError = null;
            if (!string.IsNullOrWhiteSpace(Query.Text))
            {
                if (activeDateFilter is { } df)
                {
                    if (df.NeedsArchive && !archiveStarted)
                    {
                        archiveStarted = true;
                        _ = FetchArchiveAsync(extraOnly: false);
                    }
                }
                else if (IsFullHistoryMode)
                    StartFullHistoryAfterRecent();
                else if (answerSettings.SearchDays > 30 && !archiveStarted)
                {
                    archiveStarted = true;
                    _ = FetchArchiveAsync(extraOnly: false);
                }
            }
            UpdateEmpty();
            ScheduleInlineHint(immediateReset: false);
            if (!facetsLoaded)
                _ = LoadFacetsAsync();
        }
        catch (Exception error)
        {
            if (requestGeneration != generation || closed || dismissing)
                return;
            activeDateFilter = null;
            UpdateTimeRangeBadge();
            Hits.Clear();
            searchError = error.Message;
            UpdateEmpty();
        }
        finally
        {
            fetching = false;
            if (refreshPending)
            {
                refreshPending = false;
                QueueSearch(inputChanged: false);
            }
        }
    }

    private void StartFullHistoryAfterRecent()
    {
        if (answerSettings.SearchDays is > 0 and < 30)
        {
            if (!extraRecentStarted && !archiveStarted)
                _ = ExpandSub30FullHistoryAsync();
            else if (!archiveStarted && extraRecentCancellation is null)
            {
                archiveStarted = true;
                _ = FetchArchiveAsync(extraOnly: false);
            }
        }
        else if (answerSettings.SearchDays > 30)
        {
            if (!archiveStarted)
            {
                archiveStarted = true;
                _ = FetchArchiveAsync(extraOnly: false);
            }
            else if (!extraArchiveStarted && archiveCancellation is null)
            {
                extraArchiveStarted = true;
                _ = FetchArchiveAsync(extraOnly: true);
            }
        }
        else if (!archiveStarted)
        {
            archiveStarted = true;
            _ = FetchArchiveAsync(extraOnly: false);
        }
    }

    private async Task ExpandSub30FullHistoryAsync()
    {
        var requestGeneration = generation;
        if (!extraRecentStarted)
        {
            extraRecentStarted = true;
            await FetchExtraRecentAsync(append: false);
        }
        if (requestGeneration != generation || !IsFullHistoryMode || closed || dismissing)
            return;
        if (!archiveStarted)
        {
            archiveStarted = true;
            await FetchArchiveAsync(extraOnly: false);
        }
    }

    private void ToggleFullHistory()
    {
        if (backend is null || closed || dismissing)
            return;
        if (!IsFullHistoryMode)
        {
            fullHistoryOverride = true;
            fullHistoryLoaded = false;
            HideInlineHint();
            ApplySearchPages(replacePage: true);
            UpdateIndicatorState();
            UpdateTimeRangeBadge();
            if (!string.IsNullOrWhiteSpace(Query.Text))
                StartFullHistoryAfterRecent();
        }
        else
        {
            fullHistoryOverride = false;
            fullHistoryLoaded = false;
            CancelExtraArchiveOnCollapse();
            ApplySearchPages(replacePage: true);
            UpdateIndicatorState();
            UpdateTimeRangeBadge();
            UpdateEmpty();
            ScheduleInlineHint(immediateReset: true);
        }
    }

    private void ApplySearchPages(bool replacePage)
    {
        IEnumerable<MessageHit> ordered = IsRecentAtBottom
            ? (answerSettings.SearchDays > 30
                ? extraArchiveHits.Concat(recentHits).Concat(archiveHits)
                : extraRecentHits.Concat(archiveHits).Concat(recentHits))
            : recentHits.Concat(extraRecentHits).Concat(archiveHits).Concat(extraArchiveHits);
        ApplySnapshot(ordered.DistinctBy(hit => hit.Key).ToArray(), replacePage);
    }

    private async Task FetchExtraRecentAsync(bool append)
    {
        if (backend is null || closed || dismissing || extraRecentCancellation is not null)
            return;
        using var request = new CancellationTokenSource();
        extraRecentCancellation = request;
        var requestGeneration = generation;
        UpdateIndicatorState();
        HideInlineHint();
        UpdateEmpty();
        try
        {
            var response = await backend.RequestAsync(new()
            {
                ["query"] = Query.Text,
                ["role"] = myMessages ? "user" : "assistant",
                ["days"] = 30,
                ["until_days"] = answerSettings.SearchDays,
                ["offset"] = append ? extraRecentHits.Count : 0,
                ["limit"] = PageSize,
            }, request.Token);
            if (requestGeneration != generation || !IsFullHistoryMode || closed || dismissing)
                return;
            var snapshot = response.GetProperty("hits").EnumerateArray().Select(MessageHit.Read).ToArray();
            if (!append)
                extraRecentHits.Clear();
            var keys = extraRecentHits.Select(hit => hit.Key).ToHashSet();
            extraRecentHits.AddRange(snapshot.Where(hit => keys.Add(hit.Key)));
            extraRecentMore = response.GetProperty("more").GetBoolean();
            ApplySearchPages(replacePage: false);
        }
        catch (Exception error) when (!request.IsCancellationRequested && !closed && !dismissing)
        {
            extraRecentMore = false;
            archiveError = error.Message;
            if (Hits.Count > 0)
                ShowStatus(archiveError);
        }
        catch (Exception) when (request.IsCancellationRequested || closed || dismissing) { }
        finally
        {
            if (ReferenceEquals(extraRecentCancellation, request))
            {
                extraRecentCancellation = null;
                if (!closed && !dismissing)
                {
                    UpdateIndicatorState();
                    UpdateEmpty();
                }
            }
        }
    }

    private async Task FetchArchiveAsync(bool extraOnly)
    {
        if (backend is null || closed || dismissing || archiveCancellation is not null)
            return;
        using var request = new CancellationTokenSource();
        archiveCancellation = request;
        archiveFetchingExtra = extraOnly;
        var requestGeneration = generation;
        archiveError = null;
        UpdateIndicatorState();
        HideInlineHint();
        UpdateEmpty();
        var completedNormally = false;
        try
        {
            var targetList = extraOnly ? extraArchiveHits : archiveHits;
            var keys = targetList.Select(hit => hit.Key).ToHashSet();
            var days = activeDateFilter is null && !extraOnly && answerSettings.SearchDays > 30 ? answerSettings.SearchDays : 0;
            var untilDays = activeDateFilter is not null ? 30 : (extraOnly ? answerSettings.SearchDays : 30);
            int added;
            bool hasMore;
            do
            {
                var cursor = extraOnly ? extraArchiveBefore : archiveBefore;
                var nextTok = extraOnly ? extraArchiveCursor : archiveCursor;
                var archPayload = new Dictionary<string, object>
                {
                    ["archive_page"] = true, ["query"] = Query.Text, ["role"] = myMessages ? "user" : "assistant",
                    ["days"] = days, ["until_days"] = untilDays, ["before"] = cursor, ["limit"] = PageSize,
                };
                if (!string.IsNullOrEmpty(nextTok))
                    archPayload["cursor"] = nextTok;
                var response = await backend.RequestAsync(archPayload, request.Token);
                if (requestGeneration != generation || closed || dismissing)
                    return;
                if (extraOnly && !IsFullHistoryMode)
                    return;
                if (!extraOnly && answerSettings.SearchDays <= 30 && !IsFullHistoryMode && activeDateFilter is null)
                    return;
                mainIndexStale = response.TryGetProperty("indexStale", out var staleProp)
                    && staleProp.ValueKind == JsonValueKind.True;
                mainIndexUpdatedAtMs = response.TryGetProperty("indexUpdatedAt", out var updatedProp)
                    && updatedProp.ValueKind == JsonValueKind.Number
                    ? updatedProp.GetInt64()
                    : null;
                CaptureEarliestTs(response);
                var page = response.GetProperty("hits").EnumerateArray().Select(MessageHit.Read).ToArray();
                var responseMore = response.GetProperty("more").GetBoolean();
                var nextCursor = response.TryGetProperty("nextCursor", out var ncProp) && ncProp.ValueKind == JsonValueKind.String
                    ? ncProp.GetString()
                    : null;
                if (!string.IsNullOrEmpty(nextCursor))
                {
                    if (extraOnly)
                        extraArchiveCursor = nextCursor;
                    else
                        archiveCursor = nextCursor;
                    hasMore = responseMore;
                }
                else if (page.Length > 0 && page[^1].ArchiveRowid is { } lastRowid)
                {
                    if (extraOnly)
                        extraArchiveBefore = lastRowid;
                    else
                        archiveBefore = lastRowid;
                    hasMore = responseMore;
                }
                else
                {
                    hasMore = false;
                }
                if (extraOnly)
                    extraArchiveMore = hasMore;
                else
                    archiveMore = hasMore;
                var originalCount = targetList.Count;
                targetList.AddRange(page.Where(hit => keys.Add(hit.Key)));
                added = targetList.Count - originalCount;
                if (added > 0)
                    ApplySearchPages(replacePage: false);
            } while (added == 0 && hasMore);
            completedNormally = true;
        }
        catch (Exception error) when (!request.IsCancellationRequested && !closed && !dismissing)
        {
            if (extraOnly)
                extraArchiveMore = false;
            else
                archiveMore = false;
            archiveError = error is TimeoutException ? "全库查询超时，已保留近期结果" : error.Message;
            if (Hits.Count > 0)
                ShowStatus(archiveError);
        }
        catch (Exception) when (request.IsCancellationRequested || closed || dismissing) { }
        finally
        {
            if (ReferenceEquals(archiveCancellation, request))
            {
                archiveCancellation = null;
                archiveFetchingExtra = false;
                if (!closed && !dismissing)
                {
                    if (completedNormally && requestGeneration == generation && activeDateFilter is null && IsFullHistoryMode)
                    {
                        if (!extraOnly && answerSettings.SearchDays > 30 && !extraArchiveStarted)
                        {
                            extraArchiveStarted = true;
                            _ = FetchArchiveAsync(extraOnly: true);
                        }
                        else
                        {
                            fullHistoryLoaded = true;
                        }
                    }
                    UpdateIndicatorState();
                    UpdateEmpty();
                    ScheduleInlineHint(immediateReset: true);
                }
            }
        }
    }

    private void CancelExtraArchiveOnCollapse()
    {
        if (extraRecentCancellation is { } currentRecent)
        {
            extraRecentCancellation = null;
            currentRecent.Cancel();
        }
        extraRecentStarted = false;
        extraRecentMore = false;
        extraRecentHits.Clear();

        if (answerSettings.SearchDays > 30)
        {
            if (archiveFetchingExtra && archiveCancellation is { } currentExtra)
            {
                archiveCancellation = null;
                archiveFetchingExtra = false;
                currentExtra.Cancel();
                backend?.CancelArchive();
            }
            extraArchiveStarted = false;
            extraArchiveMore = false;
            extraArchiveBefore = long.MaxValue;
            extraArchiveCursor = null;
            extraArchiveHits.Clear();
            return;
        }

        if (archiveCancellation is { } currentArchive)
        {
            archiveCancellation = null;
            archiveFetchingExtra = false;
            currentArchive.Cancel();
            backend?.CancelArchive();
        }
        archiveStarted = false;
        archiveBefore = long.MaxValue;
        archiveCursor = null;
        archiveMore = false;
        archiveError = null;
        archiveHits.Clear();
        mainIndexStale = false;
        mainIndexUpdatedAtMs = null;
    }

    private void ResetArchiveSearch()
    {
        if (extraRecentCancellation is { } currentRecent)
        {
            extraRecentCancellation = null;
            currentRecent.Cancel();
        }
        extraRecentStarted = false;
        extraRecentMore = false;
        extraRecentHits.Clear();

        if (archiveCancellation is { } current)
        {
            archiveCancellation = null;
            archiveFetchingExtra = false;
            current.Cancel();
            backend?.CancelArchive();
        }
        archiveStarted = false;
        archiveBefore = long.MaxValue;
        archiveCursor = null;
        archiveMore = false;
        archiveError = null;
        archiveHits.Clear();

        extraArchiveStarted = false;
        extraArchiveMore = false;
        extraArchiveBefore = long.MaxValue;
        extraArchiveCursor = null;
        extraArchiveHits.Clear();
    }

    private void ApplySnapshot(MessageHit[] snapshot, bool replacePage)
    {
        var scroll = Results.Template.FindName("PART_ScrollViewer", Results) as ScrollViewer
                     ?? FindScrollViewer(Results);
        if (replacePage)
        {
            Hits.Clear();
            foreach (var item in snapshot)
                Hits.Add(item);
            scroll?.ScrollToTop();
            return;
        }
        var offset = (int)(scroll?.VerticalOffset ?? 0);
        var anchor = offset > 0 && offset < Hits.Count ? Hits[offset].Key : default;
        var selected = Results.SelectedItem as MessageHit;
        for (var position = 0; position < snapshot.Length; position++)
        {
            var incoming = snapshot[position];
            var existing = FindHit(incoming.Key, position);
            if (existing < 0)
                Hits.Insert(position, incoming);
            else
            {
                if (existing != position)
                    Hits.Move(existing, position);
                if (Hits[position] != incoming)
                    Hits[position] = incoming;
            }
        }
        while (Hits.Count > snapshot.Length)
            Hits.RemoveAt(Hits.Count - 1);
        if (selected is not null && FindHit(selected.Key, 0) is var selectedIndex && selectedIndex >= 0)
            Results.SelectedIndex = selectedIndex;
        if (offset > 0 && FindHit(anchor, 0) is var next && next >= 0 && next != offset)
            scroll?.ScrollToVerticalOffset(next);
    }

    private int FindHit((string File, int Seq) key, int start)
    {
        for (var index = start; index < Hits.Count; index++)
            if (Hits[index].Key == key)
                return index;
        return -1;
    }

    private static ScrollViewer? FindScrollViewer(DependencyObject parent)
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(parent); i++)
        {
            var child = VisualTreeHelper.GetChild(parent, i);
            if (child is ScrollViewer scroll)
                return scroll;
            if (FindScrollViewer(child) is { } descendant)
                return descendant;
        }
        return null;
    }

    private void QueryChanged(object sender, TextChangedEventArgs e)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(Placeholder)));
        if (IsLoaded)
        {
            ReturnFromAnswerOnEdit();
            QueueSearch(inputChanged: true);
            UpdateFieldPicker();
        }
    }

    private void QueueSearch(bool inputChanged)
    {
        if (closed || dismissing)
            return;
        if (inputChanged)
        {
            generation++;
            fullHistoryLoaded = false;
            mainIndexStale = false;
            mainIndexUpdatedAtMs = null;
            if (string.IsNullOrWhiteSpace(Query.Text))
            {
                activeDateFilter = null;
                SyncFilterBadges([]);
            }
            else if (!HasDateFilterPrefix(Query.Text))
            {
                activeDateFilter = null;
            }
            ResetArchiveSearch();
            UpdateIndicatorState();
            UpdateTimeRangeBadge();
            ScheduleInlineHint(immediateReset: true);
            resetScroll = true;
            more = false;
            debounce.Stop();
        }
        if (!debounce.IsEnabled)
            debounce.Start();
    }

    private void ChangeScope(object sender, RoutedEventArgs e) => SetScope(sender == UserScope);

    private void SetScope(bool showMyMessages)
    {
        if (myMessages != showMyMessages)
        {
            ReturnFromAnswerOnEdit();
            myMessages = showMyMessages;
            UserScope.IsChecked = myMessages;
            AgentScope.IsChecked = !myMessages;
            Hits.Clear();
            EmptyPanel.Visibility = Visibility.Collapsed;
            QueueSearch(inputChanged: true);
        }
        Query.Focus();
    }

    private async void ScrollResults(object sender, ScrollChangedEventArgs e)
    {
        var atEnd = e.VerticalOffset + e.ViewportHeight >= e.ExtentHeight - 3;
        var atOlderBoundary = IsRecentAtBottom && HasOlderSectionMore && OlderSectionHitCount > 0 &&
            e.VerticalOffset + e.ViewportHeight >= OlderSectionHitCount - 3;
        if (e.VerticalChange > 0 && (atEnd || atOlderBoundary))
            await FetchAsync(true);
    }

    private async void CopyMessage(object sender, RoutedEventArgs e)
    {
        if (sender is Button { DataContext: MessageHit hit })
            await CopyHitAsync(hit);
    }

    private async Task<bool> CopyHitAsync(MessageHit hit)
    {
        if (backend is null || closed || dismissing || copying)
            return false;
        copying = true;
        try
        {
            var request = new Dictionary<string, object>
            {
                ["copy"] = true, ["file"] = hit.File, ["seq"] = hit.Seq,
                ["ts"] = hit.Timestamp, ["preview"] = hit.Preview,
            };
            if (hit.ArchiveRowid is { } rowid)
                request["archiveRowid"] = rowid;
            var response = await backend.RequestAsync(request);
            if (closed)
                return false;
            var text = response.GetProperty("body").GetString() ?? string.Empty;
            for (var attempt = 0; ; attempt++)
            {
                try
                {
                    Clipboard.SetText(text);
                    Clipboard.Flush();
                    break;
                }
                catch (ExternalException) when (attempt < 2)
                {
                    await Task.Delay(70);
                }
            }
            ShowStatus("已复制完整原文");
            return true;
        }
        catch (Exception error)
        {
            if (!closed)
                ShowStatus("复制失败 · " + error.Message);
            return false;
        }
        finally
        {
            copying = false;
        }
    }

    private void ReturnFocusToQuery(bool scrollToTop)
    {
        lastUpTapTicks = 0;
        Results.SelectedIndex = -1;
        if (scrollToTop)
        {
            var scroll = Results.Template.FindName("PART_ScrollViewer", Results) as ScrollViewer
                         ?? FindScrollViewer(Results);
            scroll?.ScrollToTop();
        }
        Keyboard.Focus(Query);
    }

    private async void HandleKey(object sender, KeyEventArgs e)
    {
        if (e.Key != Key.Up || Keyboard.Modifiers != ModifierKeys.None)
            lastUpTapTicks = 0;
        if (HandleConversationKey(e))
            return;
        var editing = Query.IsKeyboardFocusWithin;
        if (await HandleAnswerKeyAsync(e, editing))
            return;
        if (HandleFieldPickerKey(e, editing))
            return;
        if (e.Key == Key.Escape)
        {
            e.Handled = true;
            if (editing && Query.Text.Length > 0)
                Query.Clear();
            else
                Close();
        }
        else if (e.Key == Key.Tab && activePanel == ResultsPanel &&
                 (Keyboard.Modifiers == ModifierKeys.Shift || Keyboard.Modifiers == ModifierKeys.Control) &&
                 (editing || Results.IsKeyboardFocusWithin))
        {
            e.Handled = true;
            if (!e.IsRepeat)
                SetScope(!myMessages);
        }
        else if (e.Key == Key.Tab && Keyboard.Modifiers == ModifierKeys.None && activePanel == ResultsPanel &&
                 (editing || Results.IsKeyboardFocusWithin))
        {
            e.Handled = true;
            if (!e.IsRepeat)
            {
                if (editing)
                {
                    if (!HasActiveDateFilter)
                        ToggleFullHistory();
                }
                else if ((Results.SelectedItem as MessageHit ?? (Keyboard.FocusedElement as FrameworkElement)?.DataContext as MessageHit) is { } selectedHit)
                {
                    _ = OpenConversationAsync(selectedHit);
                }
            }
        }
        else if (Keyboard.Modifiers == ModifierKeys.None && (editing || Results.IsKeyboardFocusWithin))
        {
            if (e.Key == Key.Home && !editing && Results.IsKeyboardFocusWithin)
            {
                e.Handled = true;
                ReturnFocusToQuery(scrollToTop: true);
            }
            else if (e.Key == Key.Up)
            {
                e.Handled = true;
                if (editing)
                {
                    lastUpTapTicks = 0;
                    return;
                }
                if (e.IsRepeat)
                {
                    lastUpTapTicks = 0;
                }
                else
                {
                    var now = Environment.TickCount64;
                    if (lastUpTapTicks > 0 && now - lastUpTapTicks <= DoubleUpTapMs)
                    {
                        ReturnFocusToQuery(scrollToTop: true);
                        return;
                    }
                    lastUpTapTicks = now;
                }
                await MoveSelectionAsync(-1, fromSearch: false);
            }
            else if (e.Key == Key.Down)
            {
                e.Handled = true;
                await MoveSelectionAsync(1, editing);
            }
            else if (e.Key == Key.Enter && !editing &&
                     (Results.SelectedItem as MessageHit ?? (Keyboard.FocusedElement as FrameworkElement)?.DataContext as MessageHit) is { } hit)
            {
                e.Handled = true;
                if (!e.IsRepeat && await CopyHitAsync(hit) && !closed && !dismissing)
                    Close();
            }
        }
    }

    private async Task MoveSelectionAsync(int direction, bool fromSearch)
    {
        if (!fromSearch && direction < 0 && Results.SelectedIndex <= 0)
        {
            ReturnFocusToQuery(scrollToTop: true);
            return;
        }
        if (fromSearch && resetScroll)
        {
            debounce.Stop();
            await FetchAsync(append: false);
            if (resetScroll || !Query.IsKeyboardFocusWithin)
                return;
        }
        var next = Results.SelectedIndex < 0
            ? (direction > 0 ? 0 : Hits.Count - 1)
            : Results.SelectedIndex + direction;
        if ((next == Hits.Count ||
             (IsRecentAtBottom && HasOlderSectionMore && OlderSectionHitCount > 0 && next >= OlderSectionHitCount - 1)) &&
            (more || extraRecentMore || archiveMore || extraArchiveMore))
            await FetchAsync(append: true);
        if (Hits.Count == 0 || closed || dismissing)
            return;
        var index = Math.Clamp(next, 0, Hits.Count - 1);
        Results.Focus();
        Results.SelectedIndex = index;
        Results.ScrollIntoView(Hits[index]);
    }

    protected override void OnDeactivated(EventArgs e)
    {
        base.OnDeactivated(e);
        if (!closed && !dismissing)
            Close();
    }

    protected override void OnClosing(CancelEventArgs e)
    {
        base.OnClosing(e);
        if (e.Cancel || dismissalComplete || !IsLoaded || !SystemParameters.ClientAreaAnimation)
            return;
        e.Cancel = true;
        if (dismissing)
            return;
        dismissing = true;
        CancelAnswerOperations();
        CancelConversationOperations();
        ResetArchiveSearch();
        IsHitTestVisible = false;
        var duration = TimeSpan.FromMilliseconds(155);
        var easing = new QuadraticEase { EasingMode = EasingMode.EaseOut };
        var fade = new DoubleAnimation(0, duration) { EasingFunction = easing };
        fade.Completed += (_, _) =>
        {
            dismissalComplete = true;
            Dispatcher.InvokeAsync(Close);
        };
        DismissOffset.BeginAnimation(TranslateTransform.YProperty,
            new DoubleAnimation(-8, duration) { EasingFunction = easing });
        Overlay.BeginAnimation(OpacityProperty, fade);
    }

    private void CloseWindow(object sender, RoutedEventArgs e) => Close();

    public sealed record MessageHit(
        string File,
        int Seq,
        long Timestamp,
        string Preview,
        string Label,
        long? ArchiveRowid = null,
        IReadOnlyList<TextSegment>? DisplayParts = null)
    {
        internal (string File, int Seq) Key => (File, Seq);
        public IReadOnlyList<TextSegment> DisplaySegments { get; } =
            DisplayParts is { Count: > 0 } ? DisplayParts : [new TextSegment(Preview, 0)];
        public bool HasRichDisplay => DisplayParts is { Count: > 0 };

        public bool Equals(MessageHit? other) =>
            other is not null
            && File == other.File
            && Seq == other.Seq
            && Timestamp == other.Timestamp
            && Preview == other.Preview
            && Label == other.Label
            && ArchiveRowid == other.ArchiveRowid
            && DisplaySegments.SequenceEqual(other.DisplaySegments);

        public override int GetHashCode()
        {
            var hash = new HashCode();
            hash.Add(File);
            hash.Add(Seq);
            hash.Add(Timestamp);
            hash.Add(Preview);
            hash.Add(Label);
            hash.Add(ArchiveRowid);
            foreach (var segment in DisplaySegments)
                hash.Add(segment);
            return hash.ToHashCode();
        }

        private static TextSegment[] ReadSegments(JsonElement array)
        {
            if (array.ValueKind != JsonValueKind.Array || array.GetArrayLength() == 0)
                return [];
            var list = new List<TextSegment>(array.GetArrayLength());
            foreach (var part in array.EnumerateArray())
            {
                if (part.ValueKind != JsonValueKind.Array || part.GetArrayLength() < 2)
                    continue;
                var text = part[0].GetString();
                if (!string.IsNullOrEmpty(text))
                    list.Add(new TextSegment(text, part[1].GetInt32()));
            }
            return [.. list];
        }

        internal static MessageHit Read(JsonElement value)
        {
            string Get(string name) => value.GetProperty(name).GetString() ?? string.Empty;
            var timestamp = value.GetProperty("ts").GetInt64();
            var time = DateTimeOffset.FromUnixTimeMilliseconds(timestamp).ToLocalTime();
            var label = string.Join("  ·  ", new[] { time.ToString("MM-dd HH:mm"), Get("source"),
                Get("project"), Get("title") }.Where(part => !string.IsNullOrWhiteSpace(part)));
            long? rowid = value.TryGetProperty("archiveRowid", out var archiveRowid) ? archiveRowid.GetInt64() : null;
            IReadOnlyList<TextSegment>? displayParts = null;
            if (value.TryGetProperty("displayParts", out var rawParts))
            {
                var parsed = ReadSegments(rawParts);
                if (parsed.Length > 0)
                    displayParts = parsed;
            }
            return new MessageHit(Get("file"), value.GetProperty("seq").GetInt32(), timestamp, Get("preview"), label,
                rowid, displayParts);
        }
    }
}
