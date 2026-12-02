using Avalonia.Controls;
using Avalonia.Input.Platform;

namespace AsterLink.Linux.App;

public partial class MainWindow : Window
{
    /// <summary>For the previewer of the XAML tooling only.</summary>
    public MainWindow() => InitializeComponent();

    public MainWindow(AppViewModel model)
    {
        InitializeComponent();
        DataContext = model;
        model.Confirm = (text, action) => ConfirmDialog.AskAsync(this, text, action);
        model.Launch = async url => await Launcher.LaunchUriAsync(url);
        model.CopyText = async text =>
        {
            if (Clipboard is not { } clipboard) return false;
            try
            {
                await clipboard.SetTextAsync(text);
                return true;
            }
            catch (Exception error) when (error is InvalidOperationException or IOException or TimeoutException) { return false; }
        };
    }

    public AppViewModel Model => (AppViewModel)DataContext!;

    internal ScrollViewer PageScrollViewer => PageScroll;
}
