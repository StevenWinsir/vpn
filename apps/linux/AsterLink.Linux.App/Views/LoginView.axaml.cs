using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Media;
using Avalonia.Threading;

namespace AsterLink.Linux.App.Views;

public partial class LoginView : UserControl
{
    private bool revealed;

    public LoginView()
    {
        InitializeComponent();
        PropertyChanged += (_, e) =>
        {
            if (e.Property != IsVisibleProperty || !IsVisible) return;
            // Land the cursor where the user has to type next.
            Dispatcher.UIThread.Post(() =>
            {
                if (DataContext is AppViewModel { Email.Length: > 0 }) PasswordBox.Focus();
                else EmailBox.Focus();
            }, DispatcherPriority.Input);
        };
    }

    /// <summary>"显示密码": the same box shows its characters; nothing is copied anywhere.</summary>
    private void OnReveal(object? sender, RoutedEventArgs e)
    {
        revealed = !revealed;
        PasswordBox.RevealPassword = revealed;
        RevealGlyph.Data = this.TryFindResource(revealed ? "IconEyeOff" : "IconEye", out var icon) ? icon as Geometry : null;
        var label = revealed ? "隐藏密码" : "显示密码";
        AutomationProperties.SetName(RevealButton, label);
        ToolTip.SetTip(RevealButton, label);
        PasswordBox.Focus();
        PasswordBox.CaretIndex = PasswordBox.Text?.Length ?? 0;
    }

    private async void OnSubmit(object? sender, RoutedEventArgs e)
    {
        if (DataContext is not AppViewModel model) return;
        // The password is read once, handed to the one login call, and the box is cleared on success.
        var password = PasswordBox.Text ?? "";
        try
        {
            await model.SignInAsync(password);
            if (model.IsSignedIn) PasswordBox.Clear();
        }
        catch (Exception error) { model.ReportFailure(error); }
    }
}
