using AsterLink.Shared.Snapshot;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Data.Converters;
using Avalonia.Layout;
using Avalonia.Media;

namespace AsterLink.Linux.App.Controls;

/// <summary>Converters the templates in Theme/Styles.axaml use.</summary>
public static class Converters
{
    /// <summary>A geometry carried in an untyped slot (Tag) handed to a glyph.</summary>
    public static readonly IValueConverter Geometry = new FuncValueConverter<object?, Geometry?>(value => value as Geometry);
}

/// <summary>An outline glyph and a label side by side: the content of a button with an icon (the Windows Ui.Icon).</summary>
public sealed class Labeled : StackPanel
{
    public static readonly StyledProperty<Geometry?> IconProperty = AvaloniaProperty.Register<Labeled, Geometry?>(nameof(Icon));
    public static readonly StyledProperty<string?> TextProperty = AvaloniaProperty.Register<Labeled, string?>(nameof(Text));

    private readonly Glyph glyph = new() { Width = 16, Height = 16, VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock label = new() { VerticalAlignment = VerticalAlignment.Center, TextWrapping = TextWrapping.NoWrap };

    public Labeled()
    {
        Orientation = Orientation.Horizontal;
        Spacing = 6;
        Children.Add(glyph);
        Children.Add(label);
    }

    public Geometry? Icon { get => GetValue(IconProperty); set => SetValue(IconProperty, value); }
    public string? Text { get => GetValue(TextProperty); set => SetValue(TextProperty, value); }

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs change)
    {
        base.OnPropertyChanged(change);
        if (change.Property == IconProperty) { glyph.Data = Icon; glyph.IsVisible = Icon is not null; }
        else if (change.Property == TextProperty) label.Text = Text;
    }
}

/// <summary>
/// The rate chart of the connect page: the last 60 samples, download as a filled line in the brand colour and upload dashed
/// in the warning colour, both on one scale so they compare honestly, with three faint grid lines. Display only.
/// </summary>
public sealed class RateChart : Control
{
    public const int Samples = 60;

    public static readonly StyledProperty<IReadOnlyList<MeterSample>?> HistoryProperty =
        AvaloniaProperty.Register<RateChart, IReadOnlyList<MeterSample>?>(nameof(History));

    static RateChart() => AffectsRender<RateChart>(HistoryProperty);

    public RateChart() => ActualThemeVariantChanged += (_, _) => InvalidateVisual();

    public IReadOnlyList<MeterSample>? History { get => GetValue(HistoryProperty); set => SetValue(HistoryProperty, value); }

    private IBrush? Find(string key) => this.TryFindResource(key, ActualThemeVariant, out var value) ? value as IBrush : null;

    public override void Render(DrawingContext context)
    {
        var width = Bounds.Width;
        var height = Bounds.Height;
        if (width <= 0 || height <= 0) return;
        if (Find("ChartGridBrush") is { } grid)
        {
            var pen = new Pen(grid, 1);
            foreach (var y in new[] { 0.5, Math.Round(height / 2) + 0.5, height - 0.5 }) context.DrawLine(pen, new Point(0, y), new Point(width, y));
        }
        var history = History ?? [];
        if (history.Count < 2) return;
        var samples = history.Count > Samples ? history.Skip(history.Count - Samples).ToList() : history.ToList();
        var max = Math.Max(1, samples.Max(s => Math.Max(s.Upload, s.Download)));
        Point At(int i, long value) => new((double)i / (samples.Count - 1) * width, height - (double)value / max * (height - 4) - 2);

        var down = samples.Select((s, i) => At(i, s.Download)).ToList();
        var up = samples.Select((s, i) => At(i, s.Upload)).ToList();

        var area = new StreamGeometry();
        using (var c = area.Open())
        {
            c.BeginFigure(new Point(0, height), true);
            foreach (var p in down) c.LineTo(p);
            c.LineTo(new Point(width, height));
            c.EndFigure(true);
        }
        context.DrawGeometry(Find("BrandSoftBrush"), null, area);
        if (Find("BrandBrush") is { } brand) context.DrawGeometry(null, new Pen(brand, 2, lineJoin: PenLineJoin.Round), Line(down));
        if (Find("WarnTextBrush") is { } warn) context.DrawGeometry(null, new Pen(warn, 1.5, new DashStyle([3, 2], 0), lineJoin: PenLineJoin.Round), Line(up));
    }

    private static StreamGeometry Line(IReadOnlyList<Point> points)
    {
        var geometry = new StreamGeometry();
        using var c = geometry.Open();
        c.BeginFigure(points[0], false);
        foreach (var p in points.Skip(1)) c.LineTo(p);
        c.EndFigure(false);
        return geometry;
    }
}

/// <summary>A short dash in a given stroke: the legend swatch of the upload line.</summary>
public sealed class DashSwatch : Control
{
    public static readonly StyledProperty<IBrush?> StrokeProperty = AvaloniaProperty.Register<DashSwatch, IBrush?>(nameof(Stroke));

    static DashSwatch() => AffectsRender<DashSwatch>(StrokeProperty);

    public IBrush? Stroke { get => GetValue(StrokeProperty); set => SetValue(StrokeProperty, value); }

    public override void Render(DrawingContext context)
    {
        if (Stroke is null) return;
        var y = Bounds.Height / 2;
        context.DrawLine(new Pen(Stroke, 1.5, new DashStyle([2, 1.5], 0)), new Point(0, y), new Point(Bounds.Width, y));
    }
}
