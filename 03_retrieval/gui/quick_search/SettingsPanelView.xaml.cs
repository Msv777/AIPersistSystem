using System.Windows;
using System.Windows.Controls;

namespace QuickSearch;

public partial class SettingsPanelView : UserControl
{
    internal event RoutedEventHandler? BackClicked;
    internal event SelectionChangedEventHandler? FormatChanged;
    internal event RoutedEventHandler? TestClicked;
    internal event RoutedEventHandler? SaveClicked;

    public SettingsPanelView()
    {
        InitializeComponent();
    }

    private void OnBackClick(object sender, RoutedEventArgs e) => BackClicked?.Invoke(sender, e);
    private void OnFormatChanged(object sender, SelectionChangedEventArgs e) => FormatChanged?.Invoke(sender, e);
    private void OnTestClick(object sender, RoutedEventArgs e) => TestClicked?.Invoke(sender, e);
    private void OnSaveClick(object sender, RoutedEventArgs e) => SaveClicked?.Invoke(sender, e);
}
