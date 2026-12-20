using System.Windows;
using System.Windows.Controls;

namespace QuickSearch;

public partial class AnswerPanelView : UserControl
{
    internal event RoutedEventHandler? CopyClicked;
    internal event RoutedEventHandler? BackClicked;

    public AnswerPanelView()
    {
        InitializeComponent();
    }

    private void OnCopyClick(object sender, RoutedEventArgs e) => CopyClicked?.Invoke(sender, e);
    private void OnBackClick(object sender, RoutedEventArgs e) => BackClicked?.Invoke(sender, e);
}
