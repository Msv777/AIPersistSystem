using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media.Animation;

namespace QuickSearch;

public partial class SearchWindow
{
    private AnswerSettings answerSettings = AnswerSettings.Default();
    private KeyGesture answerGesture = new(Key.Enter, ModifierKeys.Control);
    private string answerSettingsPath = "";
    private FrameworkElement? activePanel;
    private AnswerPanelView? answerView;
    private SettingsPanelView? settingsView;
    private CancellationTokenSource? answerCancellation;
    private CancellationTokenSource? testCancellation;
    private bool loadingSettings;
    private string? displayedAnswer;
    private bool viewingSource;

    private AnswerPanelView EnsureAnswerView()
    {
        if (answerView is null)
        {
            answerView = new AnswerPanelView();
            answerView.CopyClicked += CopyAnswer;
            answerView.BackClicked += ReturnToResults;
            AnswerHost.Content = answerView;
        }
        return answerView;
    }

    private SettingsPanelView EnsureSettingsView()
    {
        if (settingsView is null)
        {
            settingsView = new SettingsPanelView();
            settingsView.BackClicked += ReturnToResults;
            settingsView.FormatChanged += ApiFormatChanged;
            settingsView.TestClicked += TestAnswerApi;
            settingsView.SaveClicked += SaveAnswerSettings;
            SettingsHost.Content = settingsView;
        }
        return settingsView;
    }

    private void InitializeAnswers()
    {
        activePanel = ResultsPanel;
        var cacheIndex = Array.IndexOf(args, "--cache");
        var dataDirectory = cacheIndex >= 0 && cacheIndex + 1 < args.Length
            ? Path.GetDirectoryName(Path.GetFullPath(args[cacheIndex + 1]))!
            : Path.Combine(Path.GetDirectoryName(script)!, "data");
        answerSettingsPath = Path.Combine(dataDirectory, "quick-search-ai.json");
        try
        {
            if (File.Exists(answerSettingsPath) &&
                JsonSerializer.Deserialize<AnswerSettings>(File.ReadAllText(answerSettingsPath)) is { } saved)
            {
                saved.Validate();
                answerSettings = saved;
                answerGesture = saved.Gesture();
            }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException
                                      or ArgumentException or InvalidOperationException or NotSupportedException) { }
        UpdateAnswerHint();
    }

    private void UpdateAnswerHint()
    {
        QueryHint.Text = $"输入即搜索 · 按 {answerSettings.Shortcut} 提问";
        var scope = answerSettings.SearchDays == 0 ? "全部时间" : $"近 {answerSettings.SearchDays} 天";
        Query.ToolTip = $"普通搜索（{scope}）· 空格=与 OR/| =或 !=排除 *=通配 \"...\"=短语 · machine:/title:/project:/date: · {answerSettings.Shortcut} 提问";
        UpdateTimeRangeBadge();
    }

    private void SwitchPanel(FrameworkElement target)
    {
        if (ReferenceEquals(activePanel, target))
            return;
        if (target != ResultsPanel)
        {
            HideInlineHint();
            CloseFieldPickers();
        }
        var previous = activePanel;
        activePanel = target;
        var animate = SystemParameters.ClientAreaAnimation;
        if (previous is not null)
        {
            previous.IsHitTestVisible = false;
            if (animate)
            {
                var fade = new DoubleAnimation(0, TimeSpan.FromMilliseconds(110));
                fade.Completed += (_, _) =>
                {
                    if (!ReferenceEquals(activePanel, previous))
                        previous.Visibility = Visibility.Collapsed;
                };
                previous.BeginAnimation(OpacityProperty, fade);
            }
            else
                previous.Visibility = Visibility.Collapsed;
        }
        target.Visibility = Visibility.Visible;
        target.IsHitTestVisible = true;
        target.BeginAnimation(OpacityProperty, animate
            ? new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(175))
                { EasingFunction = new QuadraticEase { EasingMode = EasingMode.EaseOut } }
            : null);
    }

    private void ToggleAnswerSettings(object sender, RoutedEventArgs e)
    {
        if (activePanel == SettingsHost)
        {
            ShowResults();
            return;
        }
        answerCancellation?.Cancel();
        ClearAnswer();
        var view = EnsureSettingsView();
        loadingSettings = true;
        try
        {
            view.ApiFormat.SelectedIndex = answerSettings.Format switch { "OpenAI" => 1, "Claude" => 2, _ => 0 };
            WriteApiFields(answerSettings);
            view.AnswerShortcut.Text = answerSettings.Shortcut;
            view.SearchDaysField.Text = answerSettings.SearchDays.ToString(CultureInfo.InvariantCulture);
            view.ApiStatus.Text = "";
        }
        finally
        {
            loadingSettings = false;
        }
        SwitchPanel(SettingsHost);
        view.ApiKeyVariable.Focus();
    }

    private void WriteApiFields(AnswerSettings settings)
    {
        var view = EnsureSettingsView();
        view.ApiKeyVariable.Text = settings.KeyVariable;
        view.ApiModel.Text = settings.Model;
        view.ApiEndpoint.Text = settings.Endpoint;
    }

    private AnswerSettings ReadApiFields()
    {
        var view = EnsureSettingsView();
        return new(
            (string)((ComboBoxItem)view.ApiFormat.SelectedItem).Content,
            view.ApiKeyVariable.Text.Trim(), view.ApiModel.Text.Trim(),
            view.ApiEndpoint.Text.Trim(), view.AnswerShortcut.Text.Trim());
    }

    private void ApiFormatChanged(object sender, SelectionChangedEventArgs e)
    {
        if (loadingSettings || settingsView?.ApiFormat.SelectedItem is not ComboBoxItem { Content: string format })
            return;
        testCancellation?.Cancel();
        WriteApiFields(AnswerSettings.Default(format));
        settingsView.ApiStatus.Text = "";
    }

    private void SaveAnswerSettings(object sender, RoutedEventArgs e)
    {
        var view = EnsureSettingsView();
        try
        {
            if (!int.TryParse(view.SearchDaysField.Text.Trim(), NumberStyles.None, CultureInfo.InvariantCulture, out var days))
                throw new InvalidOperationException("查询天数请输入 0 或正整数。");
            var next = ReadApiFields() with { SearchDays = days };
            next.Validate();
            var gesture = next.Gesture();
            Directory.CreateDirectory(Path.GetDirectoryName(answerSettingsPath)!);
            var stagingPath = answerSettingsPath + "." + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                File.WriteAllText(stagingPath, JsonSerializer.Serialize(next));
                File.Move(stagingPath, answerSettingsPath, overwrite: true);
            }
            finally
            {
                File.Delete(stagingPath);
            }
            var scopeChanged = answerSettings.SearchDays != next.SearchDays;
            answerSettings = next;
            answerGesture = gesture;
            UpdateAnswerHint();
            if (scopeChanged)
            {
                fullHistoryOverride = null;
                fullHistoryLoaded = false;
                mainIndexStale = false;
                mainIndexUpdatedAtMs = null;
                UpdateIndicatorState();
                QueueSearch(inputChanged: true);
            }
            view.ApiStatus.Text = "已保存";
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException
                                      or InvalidOperationException or NotSupportedException)
        {
            view.ApiStatus.Text = error is IOException or UnauthorizedAccessException ? "设置未能保存" : error.Message;
        }
    }

    private async void TestAnswerApi(object sender, RoutedEventArgs e)
    {
        if (testCancellation is not null)
            return;
        var view = EnsureSettingsView();
        using var request = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        testCancellation = request;
        view.TestApiButton.IsEnabled = false;
        view.ApiStatus.Text = "正在测试…";
        try
        {
            var api = new AnswerApi(ReadApiFields());
            await api.CompleteAsync("Reply with OK.", "Connection test.", request.Token, _ => { }, maxTokens: 96);
            if (!closed && activePanel == SettingsHost)
                view.ApiStatus.Text = "连接和流式响应正常";
        }
        catch (Exception error)
        {
            if (!closed && activePanel == SettingsHost)
                view.ApiStatus.Text = error is OperationCanceledException ? "测试已结束" : DisplayApiError(error);
        }
        finally
        {
            testCancellation = null;
            if (!closed)
                view.TestApiButton.IsEnabled = true;
        }
    }

    private async Task<bool> HandleAnswerKeyAsync(KeyEventArgs e, bool editing)
    {
        if (e.Key == Key.Escape && activePanel != ResultsPanel)
        {
            e.Handled = true;
            if (answerCancellation is { IsCancellationRequested: false })
                answerCancellation.Cancel();
            else
                ReturnToResults(this, e);
            return true;
        }
        if (!editing || activePanel == SettingsHost || !answerGesture.Matches(this, e))
            return false;
        e.Handled = true;
        if (!e.IsRepeat)
            await GenerateAnswerAsync();
        return true;
    }

    private async Task GenerateAnswerAsync()
    {
        var question = Query.Text.Trim();
        if (question.Length == 0 || answerCancellation is not null)
            return;
        if (backend is null)
        {
            ShowStatus("搜索尚在启动，请稍后提问");
            return;
        }
        var view = EnsureAnswerView();
        using var request = new CancellationTokenSource(TimeSpan.FromSeconds(55));
        answerCancellation = request;
        ClearAnswer();
        view.AnswerState.Text = "正在查找对话";
        SwitchPanel(AnswerHost);
        SetAnswerActivity(true);
        try
        {
            var engine = new HistoryAnswer(backend, new AnswerApi(answerSettings));
            var sources = await engine.RunAsync(question, myMessages ? "user" : "assistant",
                phase =>
                {
                    if (IsCurrentAnswer(request))
                        view.AnswerState.Text = phase;
                },
                chunk =>
                {
                    if (!IsCurrentAnswer(request))
                        return;
                    var atEnd = view.AnswerScroll.ScrollableHeight - view.AnswerScroll.VerticalOffset < 15;
                    view.AnswerText.AppendText(chunk);
                    if (atEnd)
                        view.AnswerScroll.ScrollToEnd();
                }, request.Token);
            if (IsCurrentAnswer(request))
            {
                if (sources.Length > 0)
                    view.AnswerState.Text = "已完成";
                displayedAnswer = view.AnswerText.Text;
                AddSources(sources);
            }
        }
        catch (Exception error)
        {
            if (!closed && !dismissing && activePanel == AnswerHost)
            {
                view.AnswerState.Text = error is OperationCanceledException ? "已停止" : DisplayApiError(error);
                displayedAnswer = view.AnswerText.Text;
            }
        }
        finally
        {
            answerCancellation = null;
            if (!closed)
            {
                SetAnswerActivity(false);
                view.CopyAnswerButton.IsEnabled = !string.IsNullOrEmpty(displayedAnswer);
            }
        }
    }

    private bool IsCurrentAnswer(CancellationTokenSource request) =>
        !closed && !dismissing && activePanel == AnswerHost &&
        ReferenceEquals(answerCancellation, request) && !request.IsCancellationRequested;

    private static string DisplayApiError(Exception error) => error switch
    {
        HttpRequestException => "无法连接 API，请检查网络和地址。",
        JsonException => "API 返回了无法解析的结果。",
        TimeoutException => "检索超时，请重试。",
        InvalidOperationException => error.Message,
        _ => "问答请求未完成，请重试。",
    };

    private void AddSources(AnswerEvidence[] sources)
    {
        if (sources.Length == 0)
            return;
        var view = EnsureAnswerView();
        view.AnswerSources.Children.Add(new TextBlock { Text = "来源", Margin = new Thickness(0, 0, 0, 5) });
        foreach (var source in sources)
        {
            var button = new Button
            {
                Content = new TextBlock { Text = source.Label, TextWrapping = TextWrapping.Wrap },
                HorizontalAlignment = HorizontalAlignment.Left,
                Style = (Style)FindResource("ToolButton"),
                Margin = new Thickness(0, 0, 0, 4),
            };
            button.Click += async (_, _) => await OpenSourceAsync(source);
            view.AnswerSources.Children.Add(button);
        }
    }

    private async Task OpenSourceAsync(AnswerEvidence source)
    {
        if (backend is null)
            return;
        var view = EnsureAnswerView();
        var answer = displayedAnswer;
        try
        {
            var original = await HistoryAnswer.ReadOriginalAsync(backend, source, CancellationToken.None);
            if (closed || activePanel != AnswerHost || !ReferenceEquals(answer, displayedAnswer))
                return;
            viewingSource = true;
            view.AnswerTitle.Text = original is null ? "检索片段" : "原始消息";
            view.AnswerState.Text = source.Label;
            view.AnswerText.Text = original ?? source.Hit.Preview;
            view.AnswerSources.Visibility = Visibility.Collapsed;
            view.AnswerBackButton.Content = "返回回答";
            view.AnswerScroll.ScrollToTop();
        }
        catch (Exception error)
        {
            if (!closed && activePanel == AnswerHost)
                view.AnswerState.Text = DisplayApiError(error);
        }
    }

    private void ClearAnswer()
    {
        displayedAnswer = null;
        viewingSource = false;
        if (answerView is null)
            return;
        answerView.AnswerTitle.Text = "AI 回答";
        answerView.AnswerText.Clear();
        answerView.AnswerSources.Children.Clear();
        answerView.AnswerSources.Visibility = Visibility.Visible;
        answerView.AnswerBackButton.Content = "返回结果";
        answerView.CopyAnswerButton.IsEnabled = false;
        answerView.AnswerScroll.ScrollToTop();
    }

    private void SetAnswerActivity(bool running)
    {
        AnswerDots.BeginAnimation(OpacityProperty, running && SystemParameters.ClientAreaAnimation
            ? new DoubleAnimation(0.35, 1, TimeSpan.FromMilliseconds(540))
                { AutoReverse = true, RepeatBehavior = RepeatBehavior.Forever }
            : null);
        AnswerActivity.Visibility = running ? Visibility.Visible : Visibility.Collapsed;
        AnswerActivity.BeginAnimation(OpacityProperty, running && SystemParameters.ClientAreaAnimation
            ? new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(160))
            : null);
    }

    private void StopAnswer(object sender, RoutedEventArgs e) => answerCancellation?.Cancel();

    private void ReturnToResults(object sender, RoutedEventArgs e)
    {
        if (viewingSource && activePanel == AnswerHost && answerView is not null)
        {
            viewingSource = false;
            answerView.AnswerTitle.Text = "AI 回答";
            answerView.AnswerState.Text = "已完成";
            answerView.AnswerText.Text = displayedAnswer ?? "";
            answerView.AnswerSources.Visibility = Visibility.Visible;
            answerView.AnswerBackButton.Content = "返回结果";
            answerView.AnswerScroll.ScrollToTop();
        }
        else
            ShowResults();
    }

    private void ReturnFromAnswerOnEdit()
    {
        if (activePanel == AnswerHost)
            ShowResults();
    }

    private void ShowResults()
    {
        CancelAnswerOperations();
        SwitchPanel(ResultsPanel);
        ClearAnswer();
        Query.Focus();
        ScheduleInlineHint(immediateReset: true);
    }

    private void CancelAnswerOperations()
    {
        answerCancellation?.Cancel();
        testCancellation?.Cancel();
    }

    private void CopyAnswer(object sender, RoutedEventArgs e)
    {
        if (answerView is null || string.IsNullOrEmpty(answerView.AnswerText.Text))
            return;
        try
        {
            Clipboard.SetText(answerView.AnswerText.Text);
            answerView.AnswerState.Text = viewingSource ? "已复制原文" : "已复制回答";
        }
        catch (ExternalException)
        {
            answerView.AnswerState.Text = "剪贴板暂时不可用";
        }
    }
}
