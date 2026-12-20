using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Media.Effects;
using System.Windows.Threading;

namespace QuickSearch;

public partial class SearchWindow
{
    private ConversationPanelView? conversationView;
    private bool conversationOpen;
    private CancellationTokenSource? conversationCancellation;
    private int conversationAnimToken;
    private long conversationOpenedTick;
    private BlurEffect? backdropBlur;
    private int conversationReturnIndex = -1;
    private (string File, int Seq)? conversationReturnKey;
    private string currentConversationFile = "";
    private int currentConversationAnchorSeq;
    private string currentConversationQuery = "";
    private bool currentConversationHasEarlier;
    private bool currentConversationHasLater;
    private int currentConversationTotalItems;

    private ConversationPanelView EnsureConversationView()
    {
        if (conversationView is null)
        {
            conversationView = new ConversationPanelView();
            conversationView.BackClicked += (_, _) => CloseConversation();
            conversationView.CopyTextRequested += CopyConversationText;
            conversationView.LoadDetailRequested += FetchConversationDetailAsync;
            conversationView.LoadWindowRequested += start => _ = ReloadConversationWindowAsync(start);
            ConversationHost.Content = conversationView;
        }
        return conversationView;
    }

    private async Task OpenConversationAsync(MessageHit hit)
    {
        if (backend is null || closed || dismissing)
            return;

        HideInlineHint();
        CloseFieldPickers();

        conversationReturnIndex = Results.SelectedIndex;
        conversationReturnKey = hit.Key;
        currentConversationFile = hit.File;
        currentConversationAnchorSeq = hit.Seq;
        currentConversationQuery = Query.Text;
        currentConversationHasEarlier = false;
        currentConversationHasLater = false;
        currentConversationTotalItems = 0;

        var view = EnsureConversationView();
        var fallbackTitle = string.IsNullOrWhiteSpace(hit.Label) ? hit.File : hit.Label;
        view.ResetView(fallbackTitle, "正在读取归档会话…");

        ShowConversationOverlay();
        await LoadConversationInternalAsync(windowStart: null, scrollBehavior: ConversationScrollMode.Anchor);
    }

    private enum ConversationScrollMode
    {
        Anchor,
        Top,
        Bottom,
    }

    private async Task LoadConversationInternalAsync(int? windowStart, ConversationScrollMode scrollBehavior)
    {
        if (backend is null || closed || dismissing || !conversationOpen)
            return;

        conversationCancellation?.Cancel();
        conversationCancellation?.Dispose();
        var cts = new CancellationTokenSource();
        conversationCancellation = cts;
        var view = EnsureConversationView();

        try
        {
            var payload = new Dictionary<string, object>
            {
                ["conversation"] = true,
                ["file"] = currentConversationFile,
                ["anchorSeq"] = currentConversationAnchorSeq,
                ["query"] = currentConversationQuery,
                ["windowLimit"] = 300,
            };
            if (windowStart is { } ws)
                payload["windowStart"] = ws;

            var response = await backend.RequestAsync(payload, cts.Token);
            if (!ReferenceEquals(conversationCancellation, cts) || cts.IsCancellationRequested || !conversationOpen || closed || dismissing)
                return;

            // Let the open blur + spring transition breathe briefly before synchronous UI tree construction.
            if (windowStart is null)
            {
                var remaining = 165 - (Environment.TickCount64 - conversationOpenedTick);
                if (remaining > 15)
                    await Task.Delay((int)remaining, cts.Token);
                if (!ReferenceEquals(conversationCancellation, cts) || cts.IsCancellationRequested || !conversationOpen || closed || dismissing)
                    return;
            }

            currentConversationHasEarlier = response.TryGetProperty("hasEarlier", out var hep) && hep.ValueKind == System.Text.Json.JsonValueKind.True;
            currentConversationHasLater = response.TryGetProperty("hasLater", out var hlp) && hlp.ValueKind == System.Text.Json.JsonValueKind.True;
            currentConversationTotalItems = response.TryGetProperty("totalItems", out var tip) ? tip.GetInt32() : 0;

            view.RenderConversation(response);
            view.MessageStack.Opacity = 0;

            _ = Dispatcher.InvokeAsync(() =>
            {
                if (!conversationOpen || closed || dismissing)
                    return;
                switch (scrollBehavior)
                {
                    case ConversationScrollMode.Anchor:
                        view.FocusAnchorTurn(animate: false);
                        break;
                    case ConversationScrollMode.Top:
                        view.FocusFirstTurn(scroll: true, animate: false);
                        break;
                    case ConversationScrollMode.Bottom:
                        view.DialogScroll.UpdateLayout();
                        view.FocusLastTurn(scroll: true, animate: false);
                        break;
                }
                view.FadeInContent();
                Keyboard.Focus(view.DialogScroll);
            }, DispatcherPriority.Loaded);
        }
        catch (Exception error) when (!cts.IsCancellationRequested && !closed && !dismissing)
        {
            if (conversationOpen)
                view.ShowError("无法加载对话内容 · " + error.Message);
        }
        catch (OperationCanceledException) { }
    }

    private async Task ReloadConversationWindowAsync(int windowStart)
    {
        EnsureConversationView().LoadingBanner.Visibility = Visibility.Visible;
        await LoadConversationInternalAsync(windowStart, ConversationScrollMode.Top);
    }

    private async Task<(string Text, bool Truncated, int FullLength)> FetchConversationDetailAsync(int seq, int? blockIdx, bool full)
    {
        if (backend is null || closed || dismissing)
            return ("", false, 0);
        var payload = new Dictionary<string, object>
        {
            ["conversation_detail"] = true,
            ["file"] = currentConversationFile,
            ["seq"] = seq,
            ["full"] = full,
        };
        if (blockIdx is { } bidx)
            payload["blockIdx"] = bidx;
        var response = await backend.RequestAsync(payload);
        var text = response.GetProperty("text").GetString() ?? "";
        var truncated = response.TryGetProperty("truncated", out var trp) && trp.ValueKind == System.Text.Json.JsonValueKind.True;
        var fullLength = response.TryGetProperty("fullLength", out var flp) ? flp.GetInt32() : text.Length;
        return (text, truncated, fullLength);
    }

    private void ShowConversationOverlay()
    {
        var token = ++conversationAnimToken;
        conversationOpenedTick = Environment.TickCount64;
        conversationOpen = true;
        SearchLayer.IsHitTestVisible = false;
        ConversationLayer.Visibility = Visibility.Visible;
        ConversationLayer.IsHitTestVisible = true;

        backdropBlur = SearchLayer.Effect as BlurEffect ?? new BlurEffect
        {
            Radius = 0,
            KernelType = KernelType.Gaussian,
            RenderingBias = RenderingBias.Performance,
        };
        SearchLayer.Effect = backdropBlur;

        var cubic = new CubicEase { EasingMode = EasingMode.EaseOut };
        var quint = new QuinticEase { EasingMode = EasingMode.EaseOut };

        backdropBlur.BeginAnimation(BlurEffect.RadiusProperty,
            new DoubleAnimation(5.5, TimeSpan.FromMilliseconds(280)) { EasingFunction = cubic });
        BackdropScale.BeginAnimation(ScaleTransform.ScaleXProperty,
            new DoubleAnimation(1.018, TimeSpan.FromMilliseconds(300)) { EasingFunction = quint });
        BackdropScale.BeginAnimation(ScaleTransform.ScaleYProperty,
            new DoubleAnimation(1.018, TimeSpan.FromMilliseconds(300)) { EasingFunction = quint });
        SearchLayer.BeginAnimation(OpacityProperty,
            new DoubleAnimation(0.68, TimeSpan.FromMilliseconds(260)) { EasingFunction = cubic });

        ConversationCardHost.BeginAnimation(OpacityProperty,
            new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(220)) { EasingFunction = cubic });
        ConversationScale.BeginAnimation(ScaleTransform.ScaleXProperty,
            new DoubleAnimation(0.91, 1.0, TimeSpan.FromMilliseconds(300)) { EasingFunction = quint });
        ConversationScale.BeginAnimation(ScaleTransform.ScaleYProperty,
            new DoubleAnimation(0.91, 1.0, TimeSpan.FromMilliseconds(300)) { EasingFunction = quint });
        ConversationTranslate.BeginAnimation(TranslateTransform.YProperty,
            new DoubleAnimation(20, 0, TimeSpan.FromMilliseconds(300)) { EasingFunction = quint });

        Keyboard.Focus(EnsureConversationView().DialogScroll);
        _ = token;
    }

    private void CloseConversation()
    {
        if (!conversationOpen)
            return;
        conversationOpen = false;
        conversationCancellation?.Cancel();
        conversationView?.CancelScrollAnimation();

        var token = ++conversationAnimToken;
        SearchLayer.IsHitTestVisible = true;
        ConversationLayer.IsHitTestVisible = false;
        RestoreResultsFocusAfterConversation();

        var duration = TimeSpan.FromMilliseconds(220);
        var ease = new CubicEase { EasingMode = EasingMode.EaseOut };

        if (backdropBlur is not null)
        {
            backdropBlur.BeginAnimation(BlurEffect.RadiusProperty,
                new DoubleAnimation(0, duration) { EasingFunction = ease });
        }
        BackdropScale.BeginAnimation(ScaleTransform.ScaleXProperty,
            new DoubleAnimation(1.0, duration) { EasingFunction = ease });
        BackdropScale.BeginAnimation(ScaleTransform.ScaleYProperty,
            new DoubleAnimation(1.0, duration) { EasingFunction = ease });
        SearchLayer.BeginAnimation(OpacityProperty,
            new DoubleAnimation(1.0, duration) { EasingFunction = ease });

        var fadeOut = new DoubleAnimation(0, duration) { EasingFunction = ease };
        fadeOut.Completed += (_, _) =>
        {
            if (token != conversationAnimToken || conversationOpen)
                return;
            ConversationLayer.Visibility = Visibility.Collapsed;
            SearchLayer.Effect = null;
            backdropBlur = null;
        };
        ConversationCardHost.BeginAnimation(OpacityProperty, fadeOut);
        ConversationScale.BeginAnimation(ScaleTransform.ScaleXProperty,
            new DoubleAnimation(0.92, duration) { EasingFunction = ease });
        ConversationScale.BeginAnimation(ScaleTransform.ScaleYProperty,
            new DoubleAnimation(0.92, duration) { EasingFunction = ease });
        ConversationTranslate.BeginAnimation(TranslateTransform.YProperty,
            new DoubleAnimation(16, duration) { EasingFunction = ease });
    }

    private void RestoreResultsFocusAfterConversation()
    {
        if (Hits.Count == 0)
        {
            Keyboard.Focus(Query);
            return;
        }
        var idx = -1;
        if (conversationReturnKey is { } retKey)
            idx = FindHit(retKey, 0);
        if (idx < 0 && conversationReturnIndex >= 0)
            idx = Math.Clamp(conversationReturnIndex, 0, Hits.Count - 1);
        if (idx < 0)
            idx = 0;

        Results.SelectedIndex = idx;
        Results.ScrollIntoView(Hits[idx]);
        Results.Focus();
        _ = Dispatcher.InvokeAsync(() =>
        {
            if (conversationOpen || closed || dismissing || Results.SelectedIndex < 0)
                return;
            if (Results.ItemContainerGenerator.ContainerFromIndex(Results.SelectedIndex) is ListBoxItem item)
                Keyboard.Focus(item);
            else
                Results.Focus();
        }, DispatcherPriority.Input);
    }

    private void ConversationScrimClicked(object sender, MouseButtonEventArgs e)
    {
        e.Handled = true;
        CloseConversation();
    }

    private bool HandleConversationKey(KeyEventArgs e)
    {
        if (!conversationOpen)
            return false;

        var mod = Keyboard.Modifiers;
        if (mod == ModifierKeys.None)
        {
            switch (e.Key)
            {
                case Key.Tab:
                    e.Handled = true;
                    if (!e.IsRepeat)
                        CloseConversation();
                    return true;
                case Key.Escape:
                    e.Handled = true;
                    CloseConversation();
                    return true;
                case Key.Up:
                    e.Handled = true;
                    conversationView?.MoveTurnFocus(-1, e.IsRepeat);
                    return true;
                case Key.Down:
                    e.Handled = true;
                    conversationView?.MoveTurnFocus(1, e.IsRepeat);
                    return true;
                case Key.Enter:
                    e.Handled = true;
                    if (!e.IsRepeat)
                        _ = CopyFocusedTurnAndCloseAsync();
                    return true;
                case Key.PageUp:
                    e.Handled = true;
                    conversationView?.ScrollPage(-1);
                    return true;
                case Key.PageDown:
                    e.Handled = true;
                    conversationView?.ScrollPage(1);
                    return true;
                case Key.Home:
                    e.Handled = true;
                    HandleConversationEdgeKey(toStart: true);
                    return true;
                case Key.End:
                    e.Handled = true;
                    HandleConversationEdgeKey(toStart: false);
                    return true;
            }
        }
        else if (mod == ModifierKeys.Control)
        {
            switch (e.Key)
            {
                case Key.Up:
                    e.Handled = true;
                    conversationView?.ScrollBy(-110, e.IsRepeat);
                    return true;
                case Key.Down:
                    e.Handled = true;
                    conversationView?.ScrollBy(110, e.IsRepeat);
                    return true;
                case Key.Enter:
                    e.Handled = true;
                    if (!e.IsRepeat)
                        _ = CopyFocusedLocationAndCloseAsync();
                    return true;
                case Key.C:
                    return false;
            }
        }

        e.Handled = true;
        return true;
    }

    private void HandleConversationEdgeKey(bool toStart)
    {
        if (toStart)
        {
            if (currentConversationHasEarlier)
                _ = LoadConversationInternalAsync(0, ConversationScrollMode.Top);
            else
                conversationView?.FocusFirstTurn(scroll: true, animate: true);
        }
        else
        {
            if (currentConversationHasLater)
            {
                var tailStart = Math.Max(0, currentConversationTotalItems - 300);
                _ = LoadConversationInternalAsync(tailStart, ConversationScrollMode.Bottom);
            }
            else
            {
                conversationView?.FocusLastTurn(scroll: true, animate: true);
            }
        }
    }

    private void CancelConversationOperations()
    {
        conversationCancellation?.Cancel();
        conversationCancellation?.Dispose();
        conversationCancellation = null;
    }

    private async Task<bool> TrySetClipboardAsync(string text)
    {
        for (var attempt = 0; ; attempt++)
        {
            try
            {
                Clipboard.SetText(text);
                Clipboard.Flush();
                return true;
            }
            catch (ExternalException) when (attempt < 2)
            {
                await Task.Delay(70);
            }
            catch (ExternalException)
            {
                return false;
            }
        }
    }

    private async Task CopyFocusedTurnAndCloseAsync()
    {
        if (closed || dismissing || copying || conversationView is null)
            return;
        copying = true;
        try
        {
            var text = await conversationView.GetFocusedTurnTextAsync();
            if (closed || dismissing)
                return;
            if (string.IsNullOrEmpty(text))
            {
                ShowStatus("当前条目无正文可复制");
                return;
            }
            if (await TrySetClipboardAsync(text))
            {
                ShowStatus("已复制完整原文");
                if (!closed && !dismissing)
                    Close();
            }
            else
            {
                ShowStatus("剪贴板暂时不可用");
            }
        }
        catch (Exception error)
        {
            if (!closed && !dismissing)
                ShowStatus("复制失败 · " + error.Message);
        }
        finally
        {
            copying = false;
        }
    }

    private async Task CopyFocusedLocationAndCloseAsync()
    {
        if (closed || dismissing || copying || conversationView is null)
            return;
        var text = conversationView.BuildFocusedLocationCopyText();
        if (string.IsNullOrEmpty(text))
            return;
        copying = true;
        try
        {
            if (await TrySetClipboardAsync(text))
            {
                ShowStatus("已复制标题与聚焦位置");
                if (!closed && !dismissing)
                    Close();
            }
            else
            {
                ShowStatus("剪贴板暂时不可用");
            }
        }
        finally
        {
            copying = false;
        }
    }

    private async void CopyConversationText(string text)
    {
        if (closed || dismissing)
            return;
        if (await TrySetClipboardAsync(text))
            ShowStatus("已复制内容");
        else
            ShowStatus("剪贴板暂时不可用");
    }
}
