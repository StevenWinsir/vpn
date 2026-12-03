using System.Windows.Input;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;

namespace AsterLink.Linux.App.Controls;

/// <summary>
/// One sentence (what happened, what to do) and at most one next step, as on Windows and macOS. Text and glyph, never colour
/// alone; hidden while there is nothing to say. Kind is info, warning or danger (Theme/Styles.axaml draws each).
/// </summary>
public sealed class NoticeBar : TemplatedControl
{
    public static readonly StyledProperty<string?> TextProperty = AvaloniaProperty.Register<NoticeBar, string?>(nameof(Text));
    public static readonly StyledProperty<string> KindProperty = AvaloniaProperty.Register<NoticeBar, string>(nameof(Kind), "warning");
    public static readonly StyledProperty<string?> ActionTextProperty = AvaloniaProperty.Register<NoticeBar, string?>(nameof(ActionText));
    public static readonly StyledProperty<ICommand?> CommandProperty = AvaloniaProperty.Register<NoticeBar, ICommand?>(nameof(Command));
    public static readonly DirectProperty<NoticeBar, bool> HasActionProperty =
        AvaloniaProperty.RegisterDirect<NoticeBar, bool>(nameof(HasAction), o => o.HasAction);

    private bool hasAction;

    public NoticeBar()
    {
        IsVisible = false;
        Focusable = false;
        UpdateKind();
    }

    public string? Text { get => GetValue(TextProperty); set => SetValue(TextProperty, value); }
    public string Kind { get => GetValue(KindProperty); set => SetValue(KindProperty, value); }
    public string? ActionText { get => GetValue(ActionTextProperty); set => SetValue(ActionTextProperty, value); }
    public ICommand? Command { get => GetValue(CommandProperty); set => SetValue(CommandProperty, value); }
    public bool HasAction { get => hasAction; private set => SetAndRaise(HasActionProperty, ref hasAction, value); }

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs change)
    {
        base.OnPropertyChanged(change);
        if (change.Property == TextProperty)
        {
            IsVisible = !string.IsNullOrEmpty(Text);
            // Assistive technology announces the notice as one item (its sentence), as it shows it.
            AutomationProperties.SetName(this, Text ?? "");
        }
        else if (change.Property == KindProperty) UpdateKind();
        if (change.Property == ActionTextProperty || change.Property == CommandProperty) HasAction = !string.IsNullOrEmpty(ActionText) && Command is not null;
    }

    private void UpdateKind()
    {
        PseudoClasses.Set(":info", Kind == "info");
        PseudoClasses.Set(":warning", Kind == "warning");
        PseudoClasses.Set(":danger", Kind == "danger");
    }
}
