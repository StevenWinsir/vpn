using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Controls.Documents;
using Avalonia.Media;

namespace AsterLink.Linux.App.Controls;

/// <summary>
/// One outline icon of Theme/Icons.axaml (24 x 24, 2 px round stroke) scaled to the control's size and stroked in the
/// current text colour, the way the website and the Windows app draw them. Never filled.
/// </summary>
public sealed class Glyph : Control
{
    public static readonly StyledProperty<Geometry?> DataProperty = AvaloniaProperty.Register<Glyph, Geometry?>(nameof(Data));
    public static readonly StyledProperty<IBrush?> ForegroundProperty = TextElement.ForegroundProperty.AddOwner<Glyph>();

    static Glyph()
    {
        AffectsRender<Glyph>(DataProperty, ForegroundProperty);
        FocusableProperty.OverrideDefaultValue<Glyph>(false);
        // Defaults, not local values: a size given in a template or style must win.
        WidthProperty.OverrideDefaultValue<Glyph>(18);
        HeightProperty.OverrideDefaultValue<Glyph>(18);
    }

    public Geometry? Data { get => GetValue(DataProperty); set => SetValue(DataProperty, value); }
    public IBrush? Foreground { get => GetValue(ForegroundProperty); set => SetValue(ForegroundProperty, value); }

    public override void Render(DrawingContext context)
    {
        if (Data is null || Foreground is null || Bounds.Width <= 0 || Bounds.Height <= 0) return;
        var scale = Math.Min(Bounds.Width, Bounds.Height) / 24;
        var offset = new Vector((Bounds.Width - 24 * scale) / 2, (Bounds.Height - 24 * scale) / 2);
        using (context.PushTransform(Matrix.CreateScale(scale, scale) * Matrix.CreateTranslation(offset)))
            context.DrawGeometry(null, new Pen(Foreground, 2, null, PenLineCap.Round, PenLineJoin.Round), Data);
    }
}

/// <summary>
/// The brand mark from frontend/brand/mark.svg (Theme/Brand.axaml): the rounded plate in the brand fill with the shield,
/// stem and dot on it, or, with <see cref="Plate"/> off, the shield alone in the current text colour (the centre of the
/// connect button), cropped to the shield so it sits in the middle.
/// </summary>
public sealed class BrandMark : Control
{
    public static readonly StyledProperty<bool> PlateProperty = AvaloniaProperty.Register<BrandMark, bool>(nameof(Plate), true);
    public static readonly StyledProperty<IBrush?> ForegroundProperty = TextElement.ForegroundProperty.AddOwner<BrandMark>();

    static BrandMark()
    {
        AffectsRender<BrandMark>(PlateProperty, ForegroundProperty);
        FocusableProperty.OverrideDefaultValue<BrandMark>(false);
        WidthProperty.OverrideDefaultValue<BrandMark>(32);
        HeightProperty.OverrideDefaultValue<BrandMark>(32);
    }

    public BrandMark()
    {
        AutomationProperties.SetName(this, "AsterLink");
        ActualThemeVariantChanged += (_, _) => InvalidateVisual();
    }

    public bool Plate { get => GetValue(PlateProperty); set => SetValue(PlateProperty, value); }
    public IBrush? Foreground { get => GetValue(ForegroundProperty); set => SetValue(ForegroundProperty, value); }

    private T? Find<T>(string key) where T : class => this.TryFindResource(key, ActualThemeVariant, out var value) ? value as T : null;

    public override void Render(DrawingContext context)
    {
        var shield = Find<Geometry>("BrandShieldGeometry");
        var stem = Find<Geometry>("BrandStemGeometry");
        var dot = Find<Geometry>("BrandDotGeometry");
        var width = this.TryFindResource("BrandStrokeWidth", ActualThemeVariant, out var w) && w is double stroke ? stroke : 4.2;
        var radius = this.TryFindResource("BrandPlateRadius", ActualThemeVariant, out var r) && r is double plate ? plate : 15;
        if (shield is null || stem is null || dot is null || Bounds.Width <= 0) return;

        // The full mark is the 64 box; the glyph alone is the shield's own box (x 12..52, y 11..53 with the stroke).
        var (box, origin) = Plate ? (new Size(64, 64), new Point(0, 0)) : (new Size(40, 42), new Point(12, 11));
        var scale = Math.Min(Bounds.Width / box.Width, Bounds.Height / box.Height);
        var offset = new Vector((Bounds.Width - box.Width * scale) / 2, (Bounds.Height - box.Height * scale) / 2);
        using var _ = context.PushTransform(Matrix.CreateTranslation(-origin.X, -origin.Y) * Matrix.CreateScale(scale, scale) * Matrix.CreateTranslation(offset));
        IBrush? ink;
        if (Plate)
        {
            context.DrawRectangle(Find<IBrush>("BrandFillBrush"), null, new RoundedRect(new Rect(0, 0, 64, 64), radius));
            ink = Find<IBrush>("OnBrandBrush");
        }
        else ink = Foreground;
        if (ink is null) return;
        var pen = new Pen(ink, width, null, PenLineCap.Round, PenLineJoin.Round);
        context.DrawGeometry(null, pen, shield);
        context.DrawGeometry(null, pen, stem);
        context.DrawGeometry(ink, null, dot);
    }
}

/// <summary>
/// Equal-width columns that wrap (the Windows CardGrid): as many columns as fit at <see cref="MinItemWidth"/>, never more
/// than there are cards, each row as tall as its tallest card, never a sideways scroll.
/// </summary>
public sealed class CardGrid : Panel
{
    public static readonly StyledProperty<double> MinItemWidthProperty = AvaloniaProperty.Register<CardGrid, double>(nameof(MinItemWidth), 220);
    public static readonly StyledProperty<double> GapProperty = AvaloniaProperty.Register<CardGrid, double>(nameof(Gap), 16);

    static CardGrid() => AffectsMeasure<CardGrid>(MinItemWidthProperty, GapProperty);

    public double MinItemWidth { get => GetValue(MinItemWidthProperty); set => SetValue(MinItemWidthProperty, value); }
    public double Gap { get => GetValue(GapProperty); set => SetValue(GapProperty, value); }

    private List<Control> Shown() => [.. Children.Where(c => c.IsVisible)];

    private int Columns(double width, int count) =>
        double.IsInfinity(width) ? Math.Max(1, count) : Math.Clamp((int)Math.Floor((width + Gap) / (MinItemWidth + Gap)), 1, Math.Max(1, count));

    protected override Size MeasureOverride(Size available)
    {
        var children = Shown();
        if (children.Count == 0) return default;
        var width = double.IsInfinity(available.Width) ? children.Count * MinItemWidth + (children.Count - 1) * Gap : available.Width;
        var columns = Columns(width, children.Count);
        var cell = (width - (columns - 1) * Gap) / columns;
        double height = 0;
        for (var start = 0; start < children.Count; start += columns)
        {
            double row = 0;
            foreach (var child in children.Skip(start).Take(columns))
            {
                child.Measure(new Size(cell, double.PositiveInfinity));
                row = Math.Max(row, child.DesiredSize.Height);
            }
            height += row + (start > 0 ? Gap : 0);
        }
        return new Size(width, height);
    }

    protected override Size ArrangeOverride(Size final)
    {
        var children = Shown();
        if (children.Count == 0) return final;
        var columns = Columns(final.Width, children.Count);
        var cell = (final.Width - (columns - 1) * Gap) / columns;
        double y = 0;
        for (var start = 0; start < children.Count; start += columns)
        {
            var row = children.Skip(start).Take(columns).ToList();
            var height = row.Max(c => c.DesiredSize.Height);
            for (var i = 0; i < row.Count; i++) row[i].Arrange(new Rect(i * (cell + Gap), y, cell, height));
            y += height + Gap;
        }
        return final;
    }
}
