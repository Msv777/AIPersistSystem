using System.Text.RegularExpressions;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Input;
using System.Windows.Media;

namespace QuickSearch;

internal static class MarkdownBlocks
{
    private const int MaxRenderedBlocks = 220;
    private static readonly Regex NumberedListPattern = new(@"^(\d{1,3})\.\s+(.*)$", RegexOptions.Compiled);
    private static readonly Regex FenceStartPattern = new(@"^\s*(`{3,}|~{3,})\s*(.*)$", RegexOptions.Compiled);
    private static readonly Regex RulePattern = new(@"^\s*(?:[-*_]\s*){3,}$", RegexOptions.Compiled);
    private static readonly FontFamily MonoFont = new("Cascadia Mono, Consolas, Courier New");

    internal static StackPanel BuildContent(
        string text,
        IReadOnlyList<string>? highlightTerms,
        Action<string> copyCode,
        bool isUserBubble)
    {
        var panel = new StackPanel();
        if (string.IsNullOrEmpty(text))
            return panel;

        var lines = text.Replace("\r\n", "\n").Replace('\r', '\n').Split('\n');
        var bodyFontSize = isUserBubble ? 14.0 : 14.2;
        var i = 0;
        var blockCount = 0;

        while (i < lines.Length)
        {
            if (blockCount >= MaxRenderedBlocks)
            {
                var remaining = string.Join("\n", lines[i..]).TrimEnd();
                if (remaining.Length > 0)
                    panel.Children.Add(MakeParagraphBlock(remaining, highlightTerms, bodyFontSize, new Thickness(0, 2, 0, 0)));
                break;
            }

            var line = lines[i];
            if (string.IsNullOrWhiteSpace(line))
            {
                i++;
                continue;
            }

            var fenceMatch = FenceStartPattern.Match(line);
            if (fenceMatch.Success)
            {
                var fence = fenceMatch.Groups[1].Value;
                var fenceChar = fence[0];
                var fenceLen = fence.Length;
                var lang = fenceMatch.Groups[2].Value.Trim();
                i++;
                var codeLines = new List<string>();
                while (i < lines.Length)
                {
                    var trimmed = lines[i].Trim();
                    if (trimmed.Length >= fenceLen && trimmed.All(c => c == fenceChar))
                    {
                        i++;
                        break;
                    }
                    codeLines.Add(lines[i]);
                    i++;
                }
                panel.Children.Add(BuildCodeBlock(lang, string.Join("\n", codeLines), highlightTerms, copyCode));
                blockCount++;
                continue;
            }

            if (RulePattern.IsMatch(line))
            {
                var hr = new Border
                {
                    Height = 1,
                    Margin = new Thickness(0, 8, 0, 8),
                    Opacity = 0.65,
                };
                hr.SetResourceReference(Border.BackgroundProperty, "DimOutline");
                panel.Children.Add(hr);
                i++;
                blockCount++;
                continue;
            }

            if (line.TrimStart() is var ts && ts.StartsWith('#'))
            {
                var level = 0;
                while (level < ts.Length && level < 6 && ts[level] == '#')
                    level++;
                if (level > 0 && (level == ts.Length || char.IsWhiteSpace(ts[level])))
                {
                    var headingText = ts[level..].Trim();
                    var hSize = level == 1 ? bodyFontSize + 2.5 : (level == 2 ? bodyFontSize + 1.5 : bodyFontSize + 0.6);
                    var tb = MakeParagraphBlock(
                        headingText,
                        highlightTerms,
                        hSize,
                        new Thickness(0, panel.Children.Count == 0 ? 0 : 7, 0, 3),
                        FontWeights.SemiBold);
                    panel.Children.Add(tb);
                    i++;
                    blockCount++;
                    continue;
                }
            }

            if (ts.StartsWith('>'))
            {
                var quoteLines = new List<string>();
                while (i < lines.Length && lines[i].TrimStart().StartsWith('>'))
                {
                    var ql = lines[i].TrimStart()[1..];
                    if (ql.StartsWith(' '))
                        ql = ql[1..];
                    quoteLines.Add(ql);
                    i++;
                }
                panel.Children.Add(BuildQuoteBlock(string.Join("\n", quoteLines), highlightTerms, bodyFontSize));
                blockCount++;
                continue;
            }

            if (TryParseListLine(line, out var marker, out var itemText))
            {
                var listStack = new StackPanel { Margin = new Thickness(0, 2, 0, 5) };
                while (i < lines.Length && TryParseListLine(lines[i], out marker, out itemText))
                {
                    var rowLines = new List<string> { itemText };
                    i++;
                    while (i < lines.Length && !string.IsNullOrWhiteSpace(lines[i]) &&
                           lines[i].StartsWith("  ") && !TryParseListLine(lines[i], out _, out _) &&
                           !FenceStartPattern.IsMatch(lines[i]))
                    {
                        rowLines.Add(lines[i].TrimStart());
                        i++;
                    }
                    listStack.Children.Add(BuildListRow(marker, string.Join(" ", rowLines), highlightTerms, bodyFontSize));
                }
                panel.Children.Add(listStack);
                blockCount++;
                continue;
            }

            var paraLines = new List<string>();
            while (i < lines.Length)
            {
                var cur = lines[i];
                if (string.IsNullOrWhiteSpace(cur) ||
                    FenceStartPattern.IsMatch(cur) ||
                    RulePattern.IsMatch(cur) ||
                    cur.TrimStart().StartsWith('>'))
                    break;
                var curTrim = cur.TrimStart();
                if (curTrim.StartsWith('#'))
                {
                    var lvl = 0;
                    while (lvl < curTrim.Length && lvl < 6 && curTrim[lvl] == '#')
                        lvl++;
                    if (lvl > 0 && (lvl == curTrim.Length || char.IsWhiteSpace(curTrim[lvl])))
                        break;
                }
                if (TryParseListLine(cur, out _, out _))
                    break;
                paraLines.Add(cur);
                i++;
            }
            if (paraLines.Count > 0)
            {
                var joined = string.Join("\n", paraLines);
                var bottom = i < lines.Length ? 6 : 0;
                panel.Children.Add(MakeParagraphBlock(joined, highlightTerms, bodyFontSize, new Thickness(0, 0, 0, bottom)));
                blockCount++;
            }
        }

        return panel;
    }

    private static bool TryParseListLine(string line, out string marker, out string text)
    {
        var trimmed = line.TrimStart();
        if (trimmed.Length >= 2 && trimmed[0] is '-' or '*' or '+' && char.IsWhiteSpace(trimmed[1]))
        {
            marker = "•";
            text = trimmed[2..].TrimStart();
            return true;
        }
        var m = NumberedListPattern.Match(trimmed);
        if (m.Success)
        {
            marker = m.Groups[1].Value + ".";
            text = m.Groups[2].Value.TrimStart();
            return true;
        }
        marker = "";
        text = "";
        return false;
    }

    private static Grid BuildListRow(string marker, string text, IReadOnlyList<string>? highlightTerms, double fontSize)
    {
        var grid = new Grid { Margin = new Thickness(0, 1, 0, 2) };
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });

        var markTb = new TextBlock
        {
            Text = marker,
            FontSize = fontSize,
            FontWeight = marker == "•" ? FontWeights.Bold : FontWeights.Normal,
            Margin = new Thickness(4, 0, 8, 0),
            LineHeight = fontSize + 6,
            LineStackingStrategy = LineStackingStrategy.BlockLineHeight,
        };
        markTb.SetResourceReference(TextBlock.ForegroundProperty, "CardMeta");
        Grid.SetColumn(markTb, 0);
        grid.Children.Add(markTb);

        var bodyTb = MakeParagraphBlock(text, highlightTerms, fontSize, new Thickness(0));
        Grid.SetColumn(bodyTb, 1);
        grid.Children.Add(bodyTb);
        return grid;
    }

    private static Border BuildQuoteBlock(string text, IReadOnlyList<string>? highlightTerms, double fontSize)
    {
        var tb = MakeParagraphBlock(text, highlightTerms, fontSize - 0.5, new Thickness(0));
        tb.SetResourceReference(TextBlock.ForegroundProperty, "ScopeText");
        var border = new Border
        {
            BorderThickness = new Thickness(3, 0, 0, 0),
            Padding = new Thickness(10, 2, 0, 2),
            Margin = new Thickness(2, 3, 0, 6),
            Child = tb,
        };
        border.SetResourceReference(Border.BorderBrushProperty, "Outline");
        return border;
    }

    private static Border BuildCodeBlock(
        string lang,
        string code,
        IReadOnlyList<string>? highlightTerms,
        Action<string> copyCode)
    {
        var outer = new Border
        {
            CornerRadius = new CornerRadius(9),
            BorderThickness = new Thickness(1),
            Margin = new Thickness(0, 4, 0, 8),
        };
        outer.SetResourceReference(Border.BackgroundProperty, "CodeBlockSurface");
        outer.SetResourceReference(Border.BorderBrushProperty, "CodeBlockBorder");

        var stack = new StackPanel();
        var header = new Border
        {
            BorderThickness = new Thickness(0, 0, 0, 1),
            Padding = new Thickness(10, 4, 8, 4),
        };
        header.SetResourceReference(Border.BorderBrushProperty, "CodeBlockBorder");
        var dock = new DockPanel { LastChildFill = true };

        var copyBtn = new Button
        {
            Content = "复制代码",
            FontSize = 11,
            Padding = new Thickness(7, 2, 7, 2),
            Focusable = false,
            Cursor = Cursors.Hand,
            Background = Brushes.Transparent,
            BorderThickness = new Thickness(0),
        };
        copyBtn.SetResourceReference(Button.ForegroundProperty, "CardMeta");
        copyBtn.Click += (_, _) => copyCode(code);
        DockPanel.SetDock(copyBtn, Dock.Right);
        dock.Children.Add(copyBtn);

        var langTb = new TextBlock
        {
            Text = string.IsNullOrWhiteSpace(lang) ? "code" : lang,
            FontFamily = MonoFont,
            FontSize = 11,
            VerticalAlignment = VerticalAlignment.Center,
            TextTrimming = TextTrimming.CharacterEllipsis,
        };
        langTb.SetResourceReference(TextBlock.ForegroundProperty, "CardMeta");
        dock.Children.Add(langTb);
        header.Child = dock;
        stack.Children.Add(header);

        var codeTb = new TextBlock
        {
            FontFamily = MonoFont,
            FontSize = 12.5,
            LineHeight = 18.5,
            TextWrapping = TextWrapping.NoWrap,
        };
        codeTb.SetResourceReference(TextBlock.ForegroundProperty, "CardText");
        AddHighlightedText(codeTb.Inlines, code, highlightTerms, isBold: false, isCode: true);

        var hScroll = new ScrollViewer
        {
            HorizontalScrollBarVisibility = ScrollBarVisibility.Auto,
            VerticalScrollBarVisibility = ScrollBarVisibility.Disabled,
            Padding = new Thickness(10, 8, 10, 9),
            Focusable = false,
            Content = codeTb,
        };
        // Forward vertical mouse wheel from inner code scroll up to the dialog ScrollViewer.
        hScroll.PreviewMouseWheel += (_, e) =>
        {
            if (e.Handled || e.Delta == 0)
                return;
            e.Handled = true;
            var target = hScroll.Parent as UIElement ?? VisualTreeHelper.GetParent(hScroll) as UIElement;
            target?.RaiseEvent(new MouseWheelEventArgs(e.MouseDevice, e.Timestamp, e.Delta)
            {
                RoutedEvent = UIElement.MouseWheelEvent,
                Source = hScroll,
            });
        };

        stack.Children.Add(hScroll);
        outer.Child = stack;
        return outer;
    }

    private static TextBlock MakeParagraphBlock(
        string text,
        IReadOnlyList<string>? highlightTerms,
        double fontSize,
        Thickness margin,
        FontWeight? weight = null)
    {
        var tb = new TextBlock
        {
            TextWrapping = TextWrapping.Wrap,
            FontSize = fontSize,
            LineHeight = Math.Round(fontSize + 6.5),
            LineStackingStrategy = LineStackingStrategy.BlockLineHeight,
            Margin = margin,
        };
        if (weight is { } fw)
            tb.FontWeight = fw;
        tb.SetResourceReference(TextBlock.ForegroundProperty, "CardText");
        AddInlineFormatted(tb.Inlines, text, highlightTerms, isBaseBold: weight == FontWeights.SemiBold);
        return tb;
    }

    private static void AddInlineFormatted(
        InlineCollection inlines,
        string text,
        IReadOnlyList<string>? highlightTerms,
        bool isBaseBold)
    {
        var i = 0;
        var n = text.Length;
        var plainStart = 0;

        while (i < n)
        {
            if (text[i] == '`')
            {
                var close = text.IndexOf('`', i + 1);
                if (close > i + 1)
                {
                    if (i > plainStart)
                        AddBoldFormatted(inlines, text[plainStart..i], highlightTerms, isBaseBold);
                    AddInlineCodeSpan(inlines, text[(i + 1)..close], highlightTerms);
                    i = close + 1;
                    plainStart = i;
                    continue;
                }
            }
            i++;
        }

        if (plainStart < n)
            AddBoldFormatted(inlines, text[plainStart..], highlightTerms, isBaseBold);
    }

    private static void AddInlineCodeSpan(InlineCollection inlines, string codeText, IReadOnlyList<string>? highlightTerms)
    {
        var span = new Span
        {
            FontFamily = MonoFont,
        };
        span.SetResourceReference(TextElement.BackgroundProperty, "InlineCodeSurface");
        AddHighlightedText(span.Inlines, " " + codeText + " ", highlightTerms, isBold: false, isCode: true);
        inlines.Add(span);
    }

    private static void AddBoldFormatted(
        InlineCollection inlines,
        string text,
        IReadOnlyList<string>? highlightTerms,
        bool isBaseBold)
    {
        var i = 0;
        var n = text.Length;
        var plainStart = 0;

        while (i + 1 < n)
        {
            if (text[i] == '*' && text[i + 1] == '*')
            {
                var close = text.IndexOf("**", i + 2, StringComparison.Ordinal);
                if (close > i + 2)
                {
                    if (i > plainStart)
                        AddHighlightedText(inlines, text[plainStart..i], highlightTerms, isBold: isBaseBold, isCode: false);
                    AddHighlightedText(inlines, text[(i + 2)..close], highlightTerms, isBold: true, isCode: false);
                    i = close + 2;
                    plainStart = i;
                    continue;
                }
            }
            i++;
        }

        if (plainStart < n)
            AddHighlightedText(inlines, text[plainStart..], highlightTerms, isBold: isBaseBold, isCode: false);
    }

    private static void AddHighlightedText(
        InlineCollection inlines,
        string text,
        IReadOnlyList<string>? highlightTerms,
        bool isBold,
        bool isCode)
    {
        if (string.IsNullOrEmpty(text))
            return;
        if (highlightTerms is null || highlightTerms.Count == 0 || text.Length > 20000)
        {
            var run = new Run(text);
            if (isBold)
                run.FontWeight = FontWeights.SemiBold;
            inlines.Add(run);
            return;
        }

        var pos = 0;
        var n = text.Length;
        while (pos < n)
        {
            var bestIdx = -1;
            var bestLen = 0;
            foreach (var term in highlightTerms)
            {
                if (string.IsNullOrEmpty(term))
                    continue;
                var found = text.IndexOf(term, pos, StringComparison.OrdinalIgnoreCase);
                if (found >= 0 && (bestIdx < 0 || found < bestIdx || (found == bestIdx && term.Length > bestLen)))
                {
                    bestIdx = found;
                    bestLen = term.Length;
                }
            }

            if (bestIdx < 0)
            {
                var tail = new Run(text[pos..]);
                if (isBold)
                    tail.FontWeight = FontWeights.SemiBold;
                inlines.Add(tail);
                break;
            }

            if (bestIdx > pos)
            {
                var pre = new Run(text[pos..bestIdx]);
                if (isBold)
                    pre.FontWeight = FontWeights.SemiBold;
                inlines.Add(pre);
            }

            var hl = new Run(text.Substring(bestIdx, bestLen))
            {
                FontWeight = FontWeights.SemiBold,
            };
            if (isCode)
                hl.FontFamily = MonoFont;
            hl.SetResourceReference(TextElement.BackgroundProperty, "MarkerHighlightBrush");
            hl.SetResourceReference(TextElement.ForegroundProperty, "MarkerHighlightText");
            inlines.Add(hl);
            pos = bestIdx + bestLen;
        }
    }
}
