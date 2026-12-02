using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Layout;
using Avalonia.Media;

namespace AsterLink.Linux.App;

/// <summary>A yes/no question in a small window of its own: the sentence, "取消" (the default) and the action.</summary>
public sealed class ConfirmDialog : Window
{
    private ConfirmDialog(string text, string action)
    {
        Title = "AsterLink";
        Width = 400;
        SizeToContent = SizeToContent.Height;
        CanResize = false;
        WindowStartupLocation = WindowStartupLocation.CenterOwner;
        ShowInTaskbar = false;
        var cancel = new Button { Content = "取消", IsCancel = true, MinWidth = 88 };
        var accept = new Button { Content = action, Classes = { "primary" }, MinWidth = 88 };
        AutomationProperties.SetAutomationId(cancel, "ConfirmCancel");
        AutomationProperties.SetAutomationId(accept, "ConfirmAccept");
        cancel.Click += (_, _) => Close(false);
        accept.Click += (_, _) => Close(true);
        AutomationProperties.SetName(this, text);
        Content = new StackPanel
        {
            Margin = new Thickness(24, 22, 24, 20),
            Spacing = 20,
            Children =
            {
                new TextBlock { Text = text, FontSize = 14, TextWrapping = TextWrapping.Wrap },
                new StackPanel
                {
                    Orientation = Orientation.Horizontal, Spacing = 8, HorizontalAlignment = HorizontalAlignment.Right,
                    Children = { cancel, accept },
                },
            },
        };
        Opened += (_, _) => cancel.Focus(NavigationMethod.Tab);
    }

    /// <summary>Asks over <paramref name="owner"/>; closing the dialog any other way is "no".</summary>
    public static async Task<bool> AskAsync(Window owner, string text, string action)
    {
        var dialog = new ConfirmDialog(text, action);
        if (!owner.IsVisible) owner.Show();
        return await dialog.ShowDialog<bool?>(owner) == true;
    }
}
