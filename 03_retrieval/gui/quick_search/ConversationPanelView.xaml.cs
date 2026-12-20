using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;

namespace QuickSearch;

public partial class ConversationPanelView : UserControl
{
    private sealed class ConversationTurnEntry
    {
        public required Border Container { get; init; }
        public required bool IsUser { get; init; }
        public required bool IsAnchor { get; init; }
        public required bool Branch { get; init; }
        public required int Seq { get; init; }
        public required long Timestamp { get; init; }
        public required string Text { get; init; }
        public required bool Truncated { get; init; }
        public required int DialogIndex { get; init; }
        public required string RoleLabel { get; init; }
        public required string Model { get; init; }
        public required string AttachmentFallback { get; init; }
    }

    internal event RoutedEventHandler? BackClicked;
    internal event Action<string>? CopyTextRequested;
    internal event Func<int, int?, bool, Task<(string Text, bool Truncated, int FullLength)>>? LoadDetailRequested;
    internal event Action<int>? LoadWindowRequested;

    private FrameworkElement? anchorElement;
    private readonly List<ConversationTurnEntry> focusableTurns = [];
    private int focusedTurnIndex = -1;
    private int anchorTurnIndex = -1;
    private string currentTitle = "";
    private string currentSource = "";
    private string currentProject = "";
    private string currentMachine = "";
    private string currentFile = "";
    private string currentSessionId = "";
    private int currentDialogCount;
    private double smoothTargetOffset;
    private double smoothSpeed = 12.5;
    private bool smoothScrollHooked;
    private long lastRenderTicks;

    public ConversationPanelView()
    {
        InitializeComponent();
        Unloaded += (_, _) => CancelScrollAnimation();
    }

    private void OnFrameSizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (e.NewSize.Width > 2 && e.NewSize.Height > 2)
        {
            var clip = new RectangleGeometry(new Rect(0, 0, e.NewSize.Width - 2, e.NewSize.Height - 2), 15, 15);
            clip.Freeze();
            DialogFrame.Clip = clip;
        }
    }

    private void OnBackClick(object sender, RoutedEventArgs e) => BackClicked?.Invoke(sender, e);

    private void OnJumpAnchorClick(object sender, RoutedEventArgs e) => FocusAnchorTurn(animate: true);

    private void OnScrollPreviewMouseWheel(object sender, MouseWheelEventArgs e)
    {
        if (e.Delta == 0)
            return;
        if (e.OriginalSource is DependencyObject src)
        {
            for (var cur = src; cur is not null && !ReferenceEquals(cur, DialogScroll); cur = VisualTreeHelper.GetParent(cur))
            {
                if (cur is ScrollViewer nested && nested.ScrollableHeight > 0.5)
                {
                    var canInnerScroll = (e.Delta > 0 && nested.VerticalOffset > 0.5) ||
                                         (e.Delta < 0 && nested.VerticalOffset < nested.ScrollableHeight - 0.5);
                    if (canInnerScroll)
                        return;
                }
            }
        }
        e.Handled = true;
        ScrollBy(-e.Delta * 0.9, isRepeat: false, wheel: true);
    }

    private void OnScrollPreviewMouseDown(object sender, MouseButtonEventArgs e)
    {
        if (e.OriginalSource is DependencyObject d)
        {
            for (var cur = d; cur is not null; cur = VisualTreeHelper.GetParent(cur))
            {
                if (cur is ScrollBar or Thumb)
                {
                    CancelScrollAnimation();
                    break;
                }
            }
        }
    }

    internal void CancelScrollAnimation()
    {
        if (!smoothScrollHooked)
            return;
        CompositionTarget.Rendering -= OnSmoothScrollFrame;
        smoothScrollHooked = false;
        smoothTargetOffset = DialogScroll.VerticalOffset;
    }

    private void OnSmoothScrollFrame(object? sender, EventArgs e)
    {
        if (!smoothScrollHooked)
            return;
        var now = Stopwatch.GetTimestamp();
        var dt = Math.Clamp((now - lastRenderTicks) / (double)Stopwatch.Frequency, 0.001, 0.05);
        lastRenderTicks = now;

        var current = DialogScroll.VerticalOffset;
        var target = Math.Clamp(smoothTargetOffset, 0, DialogScroll.ScrollableHeight);
        var alpha = 1.0 - Math.Exp(-smoothSpeed * dt);
        var next = current + (target - current) * alpha;
        if (Math.Abs(target - next) < 0.45)
        {
            DialogScroll.ScrollToVerticalOffset(target);
            CancelScrollAnimation();
        }
        else
        {
            DialogScroll.ScrollToVerticalOffset(next);
        }
    }

    private void StartSmoothScroll(double destination, double speed)
    {
        smoothTargetOffset = Math.Clamp(destination, 0, DialogScroll.ScrollableHeight);
        smoothSpeed = speed;
        if (Math.Abs(smoothTargetOffset - DialogScroll.VerticalOffset) < 0.45)
        {
            CancelScrollAnimation();
            DialogScroll.ScrollToVerticalOffset(smoothTargetOffset);
            return;
        }
        if (!smoothScrollHooked)
        {
            lastRenderTicks = Stopwatch.GetTimestamp();
            smoothScrollHooked = true;
            CompositionTarget.Rendering += OnSmoothScrollFrame;
        }
    }

    internal void FadeInContent()
    {
        MessageStack.BeginAnimation(OpacityProperty,
            new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(150))
            {
                EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut },
            });
    }

    internal void ResetView(string titleText, string metaText)
    {
        CancelScrollAnimation();
        anchorElement = null;
        focusableTurns.Clear();
        focusedTurnIndex = -1;
        anchorTurnIndex = -1;
        currentTitle = titleText;
        currentSource = "";
        currentProject = "";
        currentMachine = "";
        currentFile = "";
        currentSessionId = "";
        currentDialogCount = 0;
        FocusPositionHint.Text = "";
        FocusPositionHint.Visibility = Visibility.Collapsed;
        JumpAnchorButton.Visibility = Visibility.Collapsed;
        DialogTitle.Text = titleText;
        DialogMeta.Text = metaText;
        MessageStack.BeginAnimation(OpacityProperty, null);
        MessageStack.Opacity = 1;
        MessageStack.Children.Clear();
        DialogScroll.ScrollToTop();
        smoothTargetOffset = 0;
        LoadingText.Text = "正在加载完整对话…";
        LoadingBanner.Visibility = Visibility.Visible;
    }

    internal void ShowError(string message)
    {
        CancelScrollAnimation();
        LoadingBanner.Visibility = Visibility.Collapsed;
        focusableTurns.Clear();
        focusedTurnIndex = -1;
        anchorTurnIndex = -1;
        FocusPositionHint.Text = "";
        FocusPositionHint.Visibility = Visibility.Collapsed;
        MessageStack.BeginAnimation(OpacityProperty, null);
        MessageStack.Opacity = 1;
        MessageStack.Children.Clear();
        var err = new Border
        {
            CornerRadius = new CornerRadius(10),
            Padding = new Thickness(14, 10, 14, 10),
            Margin = new Thickness(0, 8, 0, 0),
        };
        err.SetResourceReference(Border.BackgroundProperty, "EmptySurface");
        var tb = new TextBlock
        {
            Text = message,
            FontSize = 13,
            TextWrapping = TextWrapping.Wrap,
        };
        tb.SetResourceReference(TextBlock.ForegroundProperty, "WarningAccent");
        err.Child = tb;
        MessageStack.Children.Add(err);
    }

    internal void RenderConversation(JsonElement data)
    {
        CancelScrollAnimation();
        LoadingBanner.Visibility = Visibility.Collapsed;
        MessageStack.BeginAnimation(OpacityProperty, null);
        MessageStack.Opacity = 1;
        MessageStack.Children.Clear();
        anchorElement = null;
        focusableTurns.Clear();
        focusedTurnIndex = -1;
        anchorTurnIndex = -1;
        FocusPositionHint.Text = "";
        FocusPositionHint.Visibility = Visibility.Collapsed;

        var title = data.TryGetProperty("title", out var tp) ? tp.GetString() : null;
        var source = data.TryGetProperty("source", out var sp) ? sp.GetString() ?? "" : "";
        var project = data.TryGetProperty("project", out var pp) ? pp.GetString() ?? "" : "";
        var machine = data.TryGetProperty("machine", out var mp) ? mp.GetString() ?? "" : "";
        var file = data.TryGetProperty("file", out var fp) ? fp.GetString() ?? "" : "";
        var sessionId = data.TryGetProperty("sessionId", out var sidp) ? sidp.GetString() ?? "" : "";
        var userCount = data.TryGetProperty("userCount", out var ucp) ? ucp.GetInt32() : 0;
        var asstCount = data.TryGetProperty("assistantCount", out var acp) ? acp.GetInt32() : 0;
        var actCount = data.TryGetProperty("activityCount", out var actp) ? actp.GetInt32() : 0;
        var dialogCount = data.TryGetProperty("dialogCount", out var dcp) ? dcp.GetInt32() : (userCount + asstCount);

        if (!string.IsNullOrWhiteSpace(title))
        {
            DialogTitle.Text = title;
            DialogTitle.ToolTip = title;
        }
        currentTitle = !string.IsNullOrWhiteSpace(title) ? title : DialogTitle.Text;
        currentSource = source;
        currentProject = project;
        currentMachine = machine;
        currentFile = file;
        currentSessionId = sessionId;
        currentDialogCount = dialogCount;

        var metaParts = new List<string>();
        if (!string.IsNullOrWhiteSpace(source))
            metaParts.Add(FormatSourceLabel(source));
        if (!string.IsNullOrWhiteSpace(project))
            metaParts.Add(project);
        if (!string.IsNullOrWhiteSpace(machine))
            metaParts.Add(machine);
        metaParts.Add($"用户 {userCount} · 回复 {asstCount}" + (actCount > 0 ? $" · 已折叠步骤 {actCount}" : ""));
        DialogMeta.Text = string.Join("  ·  ", metaParts);

        var highlightTerms = new List<string>();
        if (data.TryGetProperty("highlightTerms", out var hp) && hp.ValueKind == JsonValueKind.Array)
        {
            foreach (var h in hp.EnumerateArray())
            {
                var s = h.GetString();
                if (!string.IsNullOrWhiteSpace(s))
                    highlightTerms.Add(s);
            }
        }

        var hasEarlier = data.TryGetProperty("hasEarlier", out var hep) && hep.ValueKind == JsonValueKind.True;
        var hasLater = data.TryGetProperty("hasLater", out var hlp) && hlp.ValueKind == JsonValueKind.True;
        var windowStart = data.TryGetProperty("windowStart", out var wsp) ? wsp.GetInt32() : 0;
        var windowEnd = data.TryGetProperty("windowEnd", out var wep) ? wep.GetInt32() : 0;
        var totalItems = data.TryGetProperty("totalItems", out var tip) ? tip.GetInt32() : 0;
        var anchorIndex = data.TryGetProperty("anchorIndex", out var aip) ? aip.GetInt32() : -1;

        if (hasEarlier)
        {
            MessageStack.Children.Add(BuildWindowNavButton(
                $"加载更早的对话（当前第 {windowStart + 1}–{windowEnd} / 共 {totalItems} 段）",
                () => LoadWindowRequested?.Invoke(Math.Max(0, windowStart - 240)),
                new Thickness(0, 0, 0, 14)));
        }

        if (!data.TryGetProperty("items", out var itemsProp) || itemsProp.ValueKind != JsonValueKind.Array || itemsProp.GetArrayLength() == 0)
        {
            var emptyTb = new TextBlock
            {
                Text = "该会话暂无可显示的对话正文",
                FontSize = 13.5,
                Margin = new Thickness(0, 10, 0, 0),
            };
            emptyTb.SetResourceReference(TextBlock.ForegroundProperty, "EmptyText");
            MessageStack.Children.Add(emptyTb);
            JumpAnchorButton.Visibility = Visibility.Collapsed;
            return;
        }

        var idx = 0;
        var items = itemsProp.EnumerateArray().ToArray();
        foreach (var item in items)
        {
            var kind = item.TryGetProperty("kind", out var kp) ? kp.GetString() : "";
            var isAnchor = idx == anchorIndex;
            var nextKind = idx + 1 < items.Length && items[idx + 1].TryGetProperty("kind", out var nkp) ? nkp.GetString() : "";
            var showDivider = kind == "assistant" && nextKind == "user";
            FrameworkElement? built = kind switch
            {
                "user" => BuildUserTurn(item, isAnchor, highlightTerms),
                "assistant" => BuildAssistantTurn(item, source, isAnchor, highlightTerms, showDivider),
                "activity" => BuildActivityGroup(item),
                _ => null,
            };
            if (built is not null)
            {
                MessageStack.Children.Add(built);
                if (isAnchor)
                    anchorElement = built;
                if (showDivider)
                {
                    var sep = new Border
                    {
                        Height = 1,
                        Margin = new Thickness(12, 4, 12, 12),
                        Opacity = 0.45,
                    };
                    sep.SetResourceReference(Border.BackgroundProperty, "DimOutline");
                    MessageStack.Children.Add(sep);
                }
            }
            idx++;
        }

        if (hasLater)
        {
            MessageStack.Children.Add(BuildWindowNavButton(
                $"加载后续对话（当前第 {windowStart + 1}–{windowEnd} / 共 {totalItems} 段）",
                () => LoadWindowRequested?.Invoke(windowEnd),
                new Thickness(0, 10, 0, 0)));
        }

        JumpAnchorButton.Visibility = anchorElement is not null ? Visibility.Visible : Visibility.Collapsed;
    }

    private Button BuildWindowNavButton(string caption, Action onClick, Thickness margin)
    {
        var btn = new Button
        {
            Content = caption,
            HorizontalAlignment = HorizontalAlignment.Center,
            Focusable = false,
            Margin = margin,
            Padding = new Thickness(14, 6, 14, 6),
            Style = (Style)TryFindResource("ToolButton"),
        };
        btn.Click += (_, _) => onClick();
        return btn;
    }

    private Border BuildUserTurn(JsonElement item, bool isAnchor, IReadOnlyList<string> highlightTerms)
    {
        var seq = item.TryGetProperty("seq", out var sqp) ? sqp.GetInt32() : 0;
        var ts = item.TryGetProperty("ts", out var tsp) ? tsp.GetInt64() : 0;
        var text = item.TryGetProperty("text", out var txp) ? txp.GetString() ?? "" : "";
        var branch = item.TryGetProperty("branch", out var bp) && bp.ValueKind == JsonValueKind.True;
        var truncated = item.TryGetProperty("truncated", out var trp) && trp.ValueKind == JsonValueKind.True;
        var dialogIndex = item.TryGetProperty("dialogIndex", out var dip) && dip.GetInt32() > 0
            ? dip.GetInt32()
            : focusableTurns.Count + 1;

        var bubble = new Border
        {
            HorizontalAlignment = HorizontalAlignment.Right,
            MinWidth = 136,
            MaxWidth = 532,
            CornerRadius = new CornerRadius(14, 14, 4, 14),
            Padding = isAnchor ? new Thickness(13.5, 8.5, 13.5, 9.5) : new Thickness(14, 9, 14, 10),
            Margin = new Thickness(64, 2, 4, 14),
            BorderThickness = new Thickness(isAnchor ? 1.5 : 1),
        };
        bubble.SetResourceReference(Border.BackgroundProperty, "UserBubbleSurface");
        bubble.SetResourceReference(Border.BorderBrushProperty, isAnchor ? "Accent" : "UserBubbleBorder");

        var content = new StackPanel();
        var topRow = new DockPanel { LastChildFill = true, Margin = new Thickness(0, 0, 0, 5) };

        var copyBtn = MakeSubtleActionButton("复制");
        copyBtn.Click += async (_, _) => await CopyMessageAsync(seq, text, truncated);
        DockPanel.SetDock(copyBtn, Dock.Right);
        topRow.Children.Add(copyBtn);

        var metaPanel = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        if (isAnchor)
            metaPanel.Children.Add(MakePill("当前命中", "MoreMatchBadgeBg", "MoreMatchBadgeBorder", "MoreMatchBadgeText"));
        if (branch)
            metaPanel.Children.Add(MakePill("分支", "ScopeSurface", "ScopeOutline", "CardMeta"));
        if (ts > 0)
        {
            var stamp = new TextBlock
            {
                Text = FormatTimestamp(ts),
                FontSize = 11,
                VerticalAlignment = VerticalAlignment.Center,
            };
            stamp.SetResourceReference(TextBlock.ForegroundProperty, "CardMeta");
            metaPanel.Children.Add(stamp);
        }
        topRow.Children.Add(metaPanel);
        content.Children.Add(topRow);

        var attachmentLabels = new List<string>();
        if (item.TryGetProperty("attachments", out var attProp) && attProp.ValueKind == JsonValueKind.Array && attProp.GetArrayLength() > 0)
        {
            var attPanel = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 5) };
            foreach (var att in attProp.EnumerateArray())
            {
                var label = att.GetString();
                if (!string.IsNullOrWhiteSpace(label))
                {
                    attachmentLabels.Add(label);
                    attPanel.Children.Add(MakePill(label, "ScopeSurface", "ScopeOutline", "ScopeText"));
                }
            }
            content.Children.Add(attPanel);
        }

        if (!string.IsNullOrEmpty(text))
            content.Children.Add(MarkdownBlocks.BuildContent(text, highlightTerms, code => CopyTextRequested?.Invoke(code), isUserBubble: true));

        if (truncated)
            content.Children.Add(MakeTruncatedHint(seq, text));

        bubble.Child = content;
        var entryIndex = focusableTurns.Count;
        focusableTurns.Add(new ConversationTurnEntry
        {
            Container = bubble,
            IsUser = true,
            IsAnchor = isAnchor,
            Branch = branch,
            Seq = seq,
            Timestamp = ts,
            Text = text,
            Truncated = truncated,
            DialogIndex = dialogIndex,
            RoleLabel = "我的消息",
            Model = "",
            AttachmentFallback = string.Join(" ", attachmentLabels),
        });
        if (isAnchor)
            anchorTurnIndex = entryIndex;
        bubble.PreviewMouseLeftButtonDown += (_, _) => SetFocusedTurn(entryIndex, scroll: false, animate: false);
        return bubble;
    }

    private Border BuildAssistantTurn(
        JsonElement item,
        string source,
        bool isAnchor,
        IReadOnlyList<string> highlightTerms,
        bool showDivider)
    {
        var seq = item.TryGetProperty("seq", out var sqp) ? sqp.GetInt32() : 0;
        var ts = item.TryGetProperty("ts", out var tsp) ? tsp.GetInt64() : 0;
        var text = item.TryGetProperty("text", out var txp) ? txp.GetString() ?? "" : "";
        var model = item.TryGetProperty("model", out var mlp) ? mlp.GetString() ?? "" : "";
        var branch = item.TryGetProperty("branch", out var bp) && bp.ValueKind == JsonValueKind.True;
        var truncated = item.TryGetProperty("truncated", out var trp) && trp.ValueKind == JsonValueKind.True;
        var dialogIndex = item.TryGetProperty("dialogIndex", out var dip) && dip.GetInt32() > 0
            ? dip.GetInt32()
            : focusableTurns.Count + 1;
        var sourceLabel = FormatSourceLabel(source);

        var container = new Border
        {
            HorizontalAlignment = HorizontalAlignment.Stretch,
            Margin = new Thickness(0, 2, 0, showDivider ? 4 : 14),
            Padding = new Thickness(10, 6, 10, 8),
            BorderThickness = new Thickness(3, 1, 1, 1),
            CornerRadius = new CornerRadius(10),
            Background = Brushes.Transparent,
            BorderBrush = Brushes.Transparent,
        };

        var stack = new StackPanel();
        var header = new DockPanel { LastChildFill = true, Margin = new Thickness(0, 0, 0, 6) };

        var copyBtn = MakeSubtleActionButton("复制");
        copyBtn.Click += async (_, _) => await CopyMessageAsync(seq, text, truncated);
        DockPanel.SetDock(copyBtn, Dock.Right);
        header.Children.Add(copyBtn);

        var leftMeta = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        var dot = new Border
        {
            Width = 7,
            Height = 7,
            CornerRadius = new CornerRadius(4),
            Margin = new Thickness(0, 0, 7, 0),
            VerticalAlignment = VerticalAlignment.Center,
        };
        dot.SetResourceReference(Border.BackgroundProperty, "Accent");
        leftMeta.Children.Add(dot);

        var roleText = new TextBlock
        {
            Text = sourceLabel,
            FontSize = 12,
            FontWeight = FontWeights.SemiBold,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(0, 0, 6, 0),
        };
        roleText.SetResourceReference(TextBlock.ForegroundProperty, "CardMeta");
        leftMeta.Children.Add(roleText);

        if (!string.IsNullOrWhiteSpace(model))
            leftMeta.Children.Add(MakePill(model, "ScopeSurface", "ScopeOutline", "ScopeText"));
        if (branch)
            leftMeta.Children.Add(MakePill("分支", "ScopeSurface", "ScopeOutline", "CardMeta"));
        if (isAnchor)
            leftMeta.Children.Add(MakePill("当前命中", "MoreMatchBadgeBg", "MoreMatchBadgeBorder", "MoreMatchBadgeText"));
        if (ts > 0)
        {
            var stamp = new TextBlock
            {
                Text = FormatTimestamp(ts),
                FontSize = 11.5,
                VerticalAlignment = VerticalAlignment.Center,
            };
            stamp.SetResourceReference(TextBlock.ForegroundProperty, "PlaceholderText");
            leftMeta.Children.Add(stamp);
        }

        header.Children.Add(leftMeta);
        stack.Children.Add(header);

        if (!string.IsNullOrEmpty(text))
            stack.Children.Add(MarkdownBlocks.BuildContent(text, highlightTerms, code => CopyTextRequested?.Invoke(code), isUserBubble: false));

        if (truncated)
            stack.Children.Add(MakeTruncatedHint(seq, text));

        container.Child = stack;
        var entryIndex = focusableTurns.Count;
        focusableTurns.Add(new ConversationTurnEntry
        {
            Container = container,
            IsUser = false,
            IsAnchor = isAnchor,
            Branch = branch,
            Seq = seq,
            Timestamp = ts,
            Text = text,
            Truncated = truncated,
            DialogIndex = dialogIndex,
            RoleLabel = sourceLabel,
            Model = model,
            AttachmentFallback = "",
        });
        if (isAnchor)
            anchorTurnIndex = entryIndex;
        container.PreviewMouseLeftButtonDown += (_, _) => SetFocusedTurn(entryIndex, scroll: false, animate: false);
        return container;
    }

    private Border BuildActivityGroup(JsonElement group)
    {
        var summary = group.TryGetProperty("summary", out var sp) ? sp.GetString() ?? "工具调用与思考" : "工具调用与思考";
        var errorCount = group.TryGetProperty("errorCount", out var ep) ? ep.GetInt32() : 0;
        var truncatedEntries = group.TryGetProperty("truncatedEntries", out var tep) ? tep.GetInt32() : 0;

        var outer = new Border
        {
            CornerRadius = new CornerRadius(9),
            BorderThickness = new Thickness(1),
            Margin = new Thickness(0, 0, 0, 10),
        };
        outer.SetResourceReference(Border.BackgroundProperty, "ToolGroupSurface");
        outer.SetResourceReference(Border.BorderBrushProperty, "ToolGroupBorder");

        var root = new StackPanel();
        var headerBar = new Border
        {
            Padding = new Thickness(11, 6, 11, 6),
            Background = Brushes.Transparent,
            Cursor = Cursors.Hand,
        };
        var dock = new DockPanel { LastChildFill = true };

        var actionHint = new TextBlock
        {
            Text = "展开",
            FontSize = 11,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(8, 0, 0, 0),
        };
        actionHint.SetResourceReference(TextBlock.ForegroundProperty, "PlaceholderText");
        DockPanel.SetDock(actionHint, Dock.Right);
        dock.Children.Add(actionHint);

        var left = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        var chevron = new TextBlock
        {
            Text = "▸",
            FontSize = 11.5,
            Margin = new Thickness(0, 0, 6, 0),
            VerticalAlignment = VerticalAlignment.Center,
        };
        chevron.SetResourceReference(TextBlock.ForegroundProperty, "CardMeta");
        left.Children.Add(chevron);

        var summaryTb = new TextBlock
        {
            Text = summary,
            FontSize = 12,
            TextTrimming = TextTrimming.CharacterEllipsis,
            VerticalAlignment = VerticalAlignment.Center,
        };
        summaryTb.SetResourceReference(TextBlock.ForegroundProperty, errorCount > 0 ? "ErrorBadgeText" : "CardMeta");
        left.Children.Add(summaryTb);

        dock.Children.Add(left);
        headerBar.Child = dock;
        root.Children.Add(headerBar);

        var entriesPanel = new StackPanel
        {
            Visibility = Visibility.Collapsed,
            Margin = new Thickness(8, 0, 8, 8),
        };

        var builtChildren = false;
        void EnsureEntriesBuilt()
        {
            if (builtChildren)
                return;
            builtChildren = true;
            if (group.TryGetProperty("entries", out var entriesProp) && entriesProp.ValueKind == JsonValueKind.Array)
            {
                foreach (var entry in entriesProp.EnumerateArray())
                    entriesPanel.Children.Add(BuildActivityEntryRow(entry));
            }
            if (truncatedEntries > 0)
            {
                var moreNote = new TextBlock
                {
                    Text = $"… 另含 {truncatedEntries} 条中间步骤未在此展开",
                    FontSize = 11,
                    Margin = new Thickness(6, 4, 0, 0),
                };
                moreNote.SetResourceReference(TextBlock.ForegroundProperty, "PlaceholderText");
                entriesPanel.Children.Add(moreNote);
            }
        }

        headerBar.MouseLeftButtonDown += (_, e) =>
        {
            e.Handled = true;
            var expand = entriesPanel.Visibility != Visibility.Visible;
            if (expand)
                EnsureEntriesBuilt();
            entriesPanel.Visibility = expand ? Visibility.Visible : Visibility.Collapsed;
            chevron.Text = expand ? "▾" : "▸";
            actionHint.Text = expand ? "收起" : "展开";
        };

        root.Children.Add(entriesPanel);
        outer.Child = root;
        return outer;
    }

    private StackPanel BuildActivityEntryRow(JsonElement entry)
    {
        var seq = entry.TryGetProperty("seq", out var sqp) ? sqp.GetInt32() : 0;
        var blockIdx = entry.TryGetProperty("blockIdx", out var bip) ? bip.GetInt32() : 0;
        var name = entry.TryGetProperty("name", out var np) ? np.GetString() ?? "step" : "step";
        var brief = entry.TryGetProperty("brief", out var bp) ? bp.GetString() ?? "" : "";
        var isError = entry.TryGetProperty("isError", out var ep) && ep.ValueKind == JsonValueKind.True;

        var container = new StackPanel { Margin = new Thickness(0, 2, 0, 2) };
        var rowBtn = new Border
        {
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(8, 4, 8, 4),
            Background = Brushes.Transparent,
            Cursor = Cursors.Hand,
        };
        var dock = new DockPanel { LastChildFill = true };

        var toggleLabel = new TextBlock
        {
            Text = "详情",
            FontSize = 11,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(8, 0, 0, 0),
        };
        toggleLabel.SetResourceReference(TextBlock.ForegroundProperty, "PlaceholderText");
        DockPanel.SetDock(toggleLabel, Dock.Right);
        dock.Children.Add(toggleLabel);

        var pill = MakePill(
            name,
            isError ? "ErrorBadgeSurface" : "ScopeSurface",
            isError ? "ErrorBadgeSurface" : "ScopeOutline",
            isError ? "ErrorBadgeText" : "CardMeta");
        DockPanel.SetDock(pill, Dock.Left);
        dock.Children.Add(pill);

        var briefTb = new TextBlock
        {
            Text = brief,
            FontSize = 12,
            TextTrimming = TextTrimming.CharacterEllipsis,
            VerticalAlignment = VerticalAlignment.Center,
            Margin = new Thickness(2, 0, 0, 0),
        };
        briefTb.SetResourceReference(TextBlock.ForegroundProperty, isError ? "ErrorBadgeText" : "CardMeta");
        dock.Children.Add(briefTb);
        rowBtn.Child = dock;

        var detailBox = new Border
        {
            Visibility = Visibility.Collapsed,
            CornerRadius = new CornerRadius(7),
            Padding = new Thickness(9, 7, 9, 7),
            Margin = new Thickness(8, 2, 4, 4),
            BorderThickness = new Thickness(1),
        };
        detailBox.SetResourceReference(Border.BackgroundProperty, "ToolDetailSurface");
        detailBox.SetResourceReference(Border.BorderBrushProperty, "CodeBlockBorder");

        var detailText = new TextBlock
        {
            FontFamily = new FontFamily("Cascadia Mono, Consolas, Microsoft YaHei UI"),
            FontSize = 11.5,
            TextWrapping = TextWrapping.Wrap,
            Text = "正在读取详情…",
        };
        detailText.SetResourceReference(TextBlock.ForegroundProperty, "CardText");

        var detailScroll = new ScrollViewer
        {
            MaxHeight = 220,
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
            Focusable = false,
            Content = detailText,
        };
        detailBox.Child = detailScroll;

        string? cachedDetail = null;
        var loadingDetail = false;
        rowBtn.MouseLeftButtonDown += async (_, e) =>
        {
            e.Handled = true;
            var open = detailBox.Visibility != Visibility.Visible;
            detailBox.Visibility = open ? Visibility.Visible : Visibility.Collapsed;
            toggleLabel.Text = open ? "收起" : "详情";
            if (!open || cachedDetail is not null || loadingDetail || LoadDetailRequested is null)
                return;
            loadingDetail = true;
            try
            {
                var (loadedText, truncated, fullLen) = await LoadDetailRequested(seq, blockIdx, false);
                cachedDetail = truncated
                    ? loadedText + $"\n\n… [仅显示前 {loadedText.Length} 字，原文共 {fullLen} 字]"
                    : loadedText;
                detailText.Text = string.IsNullOrEmpty(cachedDetail) ? "(空)" : cachedDetail;
            }
            catch (Exception error)
            {
                detailText.Text = "读取详情失败：" + error.Message;
            }
            finally
            {
                loadingDetail = false;
            }
        };

        container.Children.Add(rowBtn);
        container.Children.Add(detailBox);
        return container;
    }

    private TextBlock MakeTruncatedHint(int seq, string fallbackText)
    {
        var tb = new TextBlock
        {
            Text = "内容较长已截取显示 · 点击右上角「复制」可复制完整原文",
            FontSize = 11,
            Margin = new Thickness(0, 6, 0, 0),
        };
        tb.SetResourceReference(TextBlock.ForegroundProperty, "PlaceholderText");
        return tb;
    }

    private async Task CopyMessageAsync(int seq, string text, bool truncated)
    {
        if (!truncated || LoadDetailRequested is null)
        {
            CopyTextRequested?.Invoke(text);
            return;
        }
        try
        {
            var (fullBody, _, _) = await LoadDetailRequested(seq, null, true);
            CopyTextRequested?.Invoke(string.IsNullOrEmpty(fullBody) ? text : fullBody);
        }
        catch (Exception)
        {
            CopyTextRequested?.Invoke(text);
        }
    }

    private static Button MakeSubtleActionButton(string label)
    {
        var btn = new Button
        {
            Content = label,
            FontSize = 11,
            Padding = new Thickness(7, 2, 7, 2),
            Focusable = false,
            Cursor = Cursors.Hand,
            Background = Brushes.Transparent,
            BorderThickness = new Thickness(0),
            Margin = new Thickness(8, 0, 0, 0),
        };
        btn.SetResourceReference(Button.ForegroundProperty, "CardMeta");
        return btn;
    }

    private static Border MakePill(string text, string bgKey, string borderKey, string fgKey)
    {
        var tb = new TextBlock
        {
            Text = text,
            FontSize = 10.5,
            FontWeight = FontWeights.SemiBold,
            MaxWidth = 175,
            TextTrimming = TextTrimming.CharacterEllipsis,
        };
        tb.SetResourceReference(TextBlock.ForegroundProperty, fgKey);
        var b = new Border
        {
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(6, 1, 6, 2),
            Margin = new Thickness(0, 0, 6, 0),
            BorderThickness = new Thickness(1),
            VerticalAlignment = VerticalAlignment.Center,
            Child = tb,
        };
        b.SetResourceReference(Border.BackgroundProperty, bgKey);
        b.SetResourceReference(Border.BorderBrushProperty, borderKey);
        return b;
    }

    private static string FormatSourceLabel(string source) => source.ToLowerInvariant() switch
    {
        "cursor" => "Cursor",
        "codex" => "Codex",
        "claude" => "Claude",
        "antigravity" => "Antigravity",
        "t3code" => "T3 Code",
        "" => "Assistant",
        _ => source,
    };

    private static string FormatTimestamp(long ts)
    {
        var local = DateTimeOffset.FromUnixTimeMilliseconds(ts).ToLocalTime();
        return local.Year == DateTimeOffset.Now.Year
            ? local.ToString("MM-dd HH:mm")
            : local.ToString("yy-MM-dd HH:mm");
    }

    private static void ApplyTurnFocusVisual(ConversationTurnEntry entry, bool focused)
    {
        if (entry.IsUser)
        {
            if (focused)
            {
                entry.Container.SetResourceReference(Border.BackgroundProperty, "SelectedSurface");
                entry.Container.SetResourceReference(Border.BorderBrushProperty, "SelectedAccent");
                entry.Container.BorderThickness = new Thickness(2);
                entry.Container.Padding = new Thickness(13, 8, 13, 9);
            }
            else
            {
                entry.Container.SetResourceReference(Border.BackgroundProperty, "UserBubbleSurface");
                entry.Container.SetResourceReference(Border.BorderBrushProperty, entry.IsAnchor ? "Accent" : "UserBubbleBorder");
                entry.Container.BorderThickness = new Thickness(entry.IsAnchor ? 1.5 : 1);
                entry.Container.Padding = entry.IsAnchor
                    ? new Thickness(13.5, 8.5, 13.5, 9.5)
                    : new Thickness(14, 9, 14, 10);
            }
            return;
        }

        if (focused)
        {
            entry.Container.SetResourceReference(Border.BackgroundProperty, "TurnFocusSurface");
            entry.Container.SetResourceReference(Border.BorderBrushProperty, "SelectedAccent");
        }
        else
        {
            entry.Container.Background = Brushes.Transparent;
            entry.Container.BorderBrush = Brushes.Transparent;
        }
    }

    internal void SetFocusedTurn(int index, bool scroll, bool animate, int direction = 0, bool isRepeat = false)
    {
        if (index < 0 || index >= focusableTurns.Count)
            return;
        if (focusedTurnIndex >= 0 && focusedTurnIndex < focusableTurns.Count && focusedTurnIndex != index)
            ApplyTurnFocusVisual(focusableTurns[focusedTurnIndex], focused: false);
        focusedTurnIndex = index;
        var entry = focusableTurns[index];
        ApplyTurnFocusVisual(entry, focused: true);
        var total = Math.Max(currentDialogCount, focusableTurns.Count);
        FocusPositionHint.Text = $"第 {entry.DialogIndex}/{total} 条 · seq {entry.Seq}";
        FocusPositionHint.Visibility = Visibility.Visible;
        if (scroll)
            ScrollTurnIntoView(index, direction, animate, isRepeat);
    }

    private void ScrollTurnIntoView(int index, int direction, bool animate, bool isRepeat)
    {
        if (index < 0 || index >= focusableTurns.Count)
            return;
        DialogScroll.UpdateLayout();
        try
        {
            var entry = focusableTurns[index];
            var turnTop = entry.Container.TransformToAncestor(MessageStack).Transform(new Point(0, 0)).Y;
            var turnH = entry.Container.ActualHeight;
            var turnBottom = turnTop + turnH;
            var viewportH = DialogScroll.ViewportHeight;
            var curOffset = smoothScrollHooked ? smoothTargetOffset : DialogScroll.VerticalOffset;
            double dest;
            if (turnH >= viewportH - 44)
            {
                dest = Math.Clamp(turnTop - 18, 0, DialogScroll.ScrollableHeight);
            }
            else if (!animate)
            {
                dest = Math.Clamp(turnTop - 40, 0, DialogScroll.ScrollableHeight);
            }
            else if (turnTop >= curOffset + 12 && turnBottom <= curOffset + viewportH - 12)
            {
                return;
            }
            else if (direction > 0 && turnBottom > curOffset + viewportH - 22 && turnTop >= curOffset - 22)
            {
                dest = Math.Clamp(turnBottom - viewportH + 22, 0, DialogScroll.ScrollableHeight);
            }
            else
            {
                dest = Math.Clamp(turnTop - 22, 0, DialogScroll.ScrollableHeight);
            }
            if (animate)
            {
                StartSmoothScroll(dest, isRepeat ? 16.0 : 13.5);
            }
            else
            {
                CancelScrollAnimation();
                DialogScroll.ScrollToVerticalOffset(dest);
                smoothTargetOffset = dest;
            }
        }
        catch (InvalidOperationException) { }
    }

    internal void MoveTurnFocus(int direction, bool isRepeat)
    {
        if (focusableTurns.Count == 0)
            return;
        if (focusedTurnIndex < 0)
        {
            SetFocusedTurn(direction > 0 ? 0 : focusableTurns.Count - 1, scroll: true, animate: true, direction: direction, isRepeat: isRepeat);
            return;
        }
        var next = Math.Clamp(focusedTurnIndex + direction, 0, focusableTurns.Count - 1);
        if (next != focusedTurnIndex)
        {
            SetFocusedTurn(next, scroll: true, animate: true, direction: direction, isRepeat: isRepeat);
            return;
        }
        if (direction < 0)
            ScrollToStart();
        else
            ScrollToEnd();
    }

    internal void FocusAnchorTurn(bool animate)
    {
        if (focusableTurns.Count == 0)
            return;
        if (anchorTurnIndex >= 0)
        {
            SetFocusedTurn(anchorTurnIndex, scroll: false, animate: false);
            ScrollToAnchor(animate);
        }
        else
        {
            SetFocusedTurn(0, scroll: false, animate: false);
        }
    }

    internal void FocusFirstTurn(bool scroll, bool animate)
    {
        if (focusableTurns.Count == 0)
        {
            if (scroll)
                ScrollToStartImmediateOrSmooth(animate);
            return;
        }
        SetFocusedTurn(0, scroll: false, animate: false);
        if (scroll)
            ScrollToStartImmediateOrSmooth(animate);
    }

    internal void FocusLastTurn(bool scroll, bool animate)
    {
        if (focusableTurns.Count == 0)
        {
            if (scroll)
                ScrollToEndImmediateOrSmooth(animate);
            return;
        }
        SetFocusedTurn(focusableTurns.Count - 1, scroll: false, animate: false);
        if (scroll)
            ScrollToEndImmediateOrSmooth(animate);
    }

    private void ScrollToStartImmediateOrSmooth(bool animate)
    {
        if (animate)
        {
            ScrollToStart();
            return;
        }
        CancelScrollAnimation();
        DialogScroll.ScrollToTop();
        smoothTargetOffset = 0;
    }

    private void ScrollToEndImmediateOrSmooth(bool animate)
    {
        DialogScroll.UpdateLayout();
        if (animate)
        {
            ScrollToEnd();
            return;
        }
        CancelScrollAnimation();
        DialogScroll.ScrollToEnd();
        smoothTargetOffset = DialogScroll.ScrollableHeight;
    }

    internal async Task<string?> GetFocusedTurnTextAsync()
    {
        if (focusedTurnIndex < 0 || focusedTurnIndex >= focusableTurns.Count)
            return null;
        var entry = focusableTurns[focusedTurnIndex];
        var text = entry.Text;
        if (entry.Truncated && LoadDetailRequested is not null)
        {
            try
            {
                var (fullBody, _, _) = await LoadDetailRequested(entry.Seq, null, true);
                if (!string.IsNullOrEmpty(fullBody))
                    text = fullBody;
            }
            catch (Exception) { }
        }
        var resolved = string.IsNullOrEmpty(text) ? entry.AttachmentFallback : text;
        return string.IsNullOrEmpty(resolved) ? null : resolved;
    }

    internal string? BuildFocusedLocationCopyText()
    {
        if (string.IsNullOrWhiteSpace(currentTitle) && string.IsNullOrWhiteSpace(currentFile))
            return null;

        var lines = new List<string>();
        var title = string.IsNullOrWhiteSpace(currentTitle) ? Path.GetFileNameWithoutExtension(currentFile) : currentTitle;
        lines.Add($"会话标题：{title}");

        var sourceParts = new List<string>();
        if (!string.IsNullOrWhiteSpace(currentSource))
            sourceParts.Add(FormatSourceLabel(currentSource));
        if (!string.IsNullOrWhiteSpace(currentMachine))
            sourceParts.Add(currentMachine);
        if (!string.IsNullOrWhiteSpace(currentProject))
            sourceParts.Add(currentProject);
        if (sourceParts.Count > 0)
            lines.Add($"来源：{string.Join(" / ", sourceParts)}");

        if (focusedTurnIndex >= 0 && focusedTurnIndex < focusableTurns.Count)
        {
            var entry = focusableTurns[focusedTurnIndex];
            var total = Math.Max(currentDialogCount, focusableTurns.Count);
            var roleDesc = entry.RoleLabel;
            if (!string.IsNullOrWhiteSpace(entry.Model))
                roleDesc += $" ({entry.Model})";
            if (entry.Branch)
                roleDesc += " · 分支";
            var locParts = new List<string> { roleDesc };
            if (entry.Timestamp > 0)
                locParts.Add(DateTimeOffset.FromUnixTimeMilliseconds(entry.Timestamp).ToLocalTime().ToString("yyyy-MM-dd HH:mm"));
            locParts.Add($"seq={entry.Seq}");
            lines.Add($"聚焦位置：第 {entry.DialogIndex}/{total} 条（{string.Join(" · ", locParts)}）");
        }

        if (!string.IsNullOrWhiteSpace(currentFile))
            lines.Add($"归档文件：{currentFile}");
        if (!string.IsNullOrWhiteSpace(currentSessionId))
            lines.Add($"Session：{currentSessionId}");

        if (focusedTurnIndex >= 0 && focusedTurnIndex < focusableTurns.Count)
        {
            var entry = focusableTurns[focusedTurnIndex];
            var raw = string.IsNullOrWhiteSpace(entry.Text) ? entry.AttachmentFallback : entry.Text;
            var singleLine = CollapseWhitespace(raw);
            if (!string.IsNullOrEmpty(singleLine))
            {
                var excerpt = singleLine.Length > 80 ? singleLine[..80] + "…" : singleLine;
                lines.Add($"摘录：{excerpt}");
            }
        }

        return string.Join(Environment.NewLine, lines);
    }

    private static string CollapseWhitespace(string text)
    {
        if (string.IsNullOrWhiteSpace(text))
            return "";
        var chars = new char[text.Length];
        var len = 0;
        var inSpace = true;
        foreach (var ch in text)
        {
            if (char.IsWhiteSpace(ch))
            {
                if (!inSpace)
                {
                    chars[len++] = ' ';
                    inSpace = true;
                }
            }
            else
            {
                chars[len++] = ch;
                inSpace = false;
            }
        }
        if (len > 0 && chars[len - 1] == ' ')
            len--;
        return new string(chars, 0, len);
    }

    internal void ScrollToAnchor(bool animate)
    {
        if (anchorElement is null)
            return;
        DialogScroll.UpdateLayout();
        try
        {
            var pt = anchorElement.TransformToAncestor(MessageStack).Transform(new Point(0, 0));
            var dest = Math.Clamp(pt.Y - 40, 0, DialogScroll.ScrollableHeight);
            if (animate)
                StartSmoothScroll(dest, 10.5);
            else
            {
                CancelScrollAnimation();
                DialogScroll.ScrollToVerticalOffset(dest);
                smoothTargetOffset = dest;
            }
        }
        catch (InvalidOperationException) { }
    }

    internal void ScrollBy(double deltaPx, bool isRepeat, bool wheel = false)
    {
        DialogScroll.UpdateLayout();
        var baseOffset = smoothScrollHooked ? smoothTargetOffset : DialogScroll.VerticalOffset;
        var speed = wheel ? 14.5 : (isRepeat ? 15.0 : 12.5);
        StartSmoothScroll(baseOffset + deltaPx, speed);
    }

    internal void ScrollPage(int direction)
    {
        DialogScroll.UpdateLayout();
        var step = Math.Max(160.0, DialogScroll.ViewportHeight * 0.85) * direction;
        var baseOffset = smoothScrollHooked ? smoothTargetOffset : DialogScroll.VerticalOffset;
        StartSmoothScroll(baseOffset + step, 10.5);
    }

    internal void ScrollToStart()
    {
        DialogScroll.UpdateLayout();
        StartSmoothScroll(0, 9.5);
    }

    internal void ScrollToEnd()
    {
        DialogScroll.UpdateLayout();
        StartSmoothScroll(DialogScroll.ScrollableHeight, 9.5);
    }
}
