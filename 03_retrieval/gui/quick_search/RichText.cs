using System.Globalization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace QuickSearch;

/// <summary>Inline text run segment with style code: 0=normal, 1=marker highlight, 3=mosaic fade-out, 4=mosaic fade-in, 5=+N yellow badge.</summary>
public sealed record TextSegment(string Text, int Style);

/// <summary>Attached inline-run binder supporting marker highlights, progressive mosaic fades, and yellow +N badges.</summary>
public static class RichText
{
    public static readonly DependencyProperty SegmentsProperty = DependencyProperty.RegisterAttached(
        "Segments",
        typeof(IReadOnlyList<TextSegment>),
        typeof(RichText),
        new PropertyMetadata(null, OnSegmentsChanged));

    public static IReadOnlyList<TextSegment>? GetSegments(DependencyObject target) =>
        (IReadOnlyList<TextSegment>?)target.GetValue(SegmentsProperty);

    public static void SetSegments(DependencyObject target, IReadOnlyList<TextSegment>? value) =>
        target.SetValue(SegmentsProperty, value);

    private static void OnSegmentsChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
    {
        if (d is not TextBlock block)
            return;
        block.Inlines.Clear();
        if (e.NewValue is not IReadOnlyList<TextSegment> segments || segments.Count == 0)
            return;

        var typeface = new Typeface(block.FontFamily, block.FontStyle, block.FontWeight, block.FontStretch);
        var fontSize = block.FontSize > 0 ? block.FontSize : 14.0;

        foreach (var segment in segments)
        {
            if (string.IsNullOrEmpty(segment.Text))
                continue;
            switch (segment.Style)
            {
                case 1:
                {
                    var run = new Run(segment.Text) { FontWeight = FontWeights.SemiBold };
                    run.SetResourceReference(TextElement.BackgroundProperty, "MarkerHighlightBrush");
                    run.SetResourceReference(TextElement.ForegroundProperty, "MarkerHighlightText");
                    block.Inlines.Add(run);
                    break;
                }
                case 3:
                case 4:
                {
                    AddMosaicChunks(block, segment.Text, fadeIn: segment.Style == 4, typeface, fontSize);
                    break;
                }
                case 5:
                {
                    var pillText = new TextBlock
                    {
                        Text = segment.Text,
                        FontFamily = block.FontFamily,
                        FontSize = Math.Max(10.5, fontSize - 2.5),
                        FontWeight = FontWeights.SemiBold,
                        VerticalAlignment = VerticalAlignment.Center,
                    };
                    pillText.SetResourceReference(TextBlock.ForegroundProperty, "MoreMatchBadgeText");
                    var pill = new Border
                    {
                        CornerRadius = new CornerRadius(5),
                        BorderThickness = new Thickness(1),
                        Padding = new Thickness(5, 0, 5, 1),
                        Margin = new Thickness(4, 0, 2, 0),
                        IsHitTestVisible = false,
                        Child = pillText,
                    };
                    pill.SetResourceReference(Border.BackgroundProperty, "MoreMatchBadgeBg");
                    pill.SetResourceReference(Border.BorderBrushProperty, "MoreMatchBadgeBorder");
                    block.Inlines.Add(new InlineUIContainer(pill)
                    {
                        BaselineAlignment = BaselineAlignment.Center,
                    });
                    break;
                }
                default:
                    block.Inlines.Add(new Run(segment.Text));
                    break;
            }
        }
    }

    private static void AddMosaicChunks(TextBlock block, string text, bool fadeIn, Typeface typeface, double fontSize)
    {
        var chunkCount = text.Length <= 4 ? 1 : (text.Length <= 8 ? 2 : 3);
        var per = (double)text.Length / chunkCount;
        for (var idx = 0; idx < chunkCount; idx++)
        {
            var start = (int)Math.Round(idx * per);
            var end = idx == chunkCount - 1 ? text.Length : (int)Math.Round((idx + 1) * per);
            if (end <= start)
                continue;
            var piece = text[start..end];
            // t represents dissolution progress: 0 = crisp, 1 = heavy mosaic fade.
            var u0 = (double)idx / chunkCount;
            var u1 = (double)(idx + 1) / chunkCount;
            var tStart = fadeIn ? 1.0 - u0 : u0;
            var tEnd = fadeIn ? 1.0 - u1 : u1;
            var mosaic = new MosaicFadeElement(piece, tStart, tEnd, typeface, fontSize);
            mosaic.SetResourceReference(MosaicFadeElement.ForegroundProperty, "CardText");
            block.Inlines.Add(new InlineUIContainer(mosaic)
            {
                BaselineAlignment = BaselineAlignment.Baseline,
            });
        }
    }
}

/// <summary>Renders a short inline text chunk with progressive left-to-right (or right-to-left) pixel mosaic dissolution.</summary>
internal sealed class MosaicFadeElement : FrameworkElement
{
    public static readonly DependencyProperty ForegroundProperty = DependencyProperty.Register(
        nameof(Foreground),
        typeof(Brush),
        typeof(MosaicFadeElement),
        new FrameworkPropertyMetadata(Brushes.White, FrameworkPropertyMetadataOptions.AffectsRender));

    private static readonly Dictionary<MosaicCacheKey, BitmapSource> BitmapCache = new();
    private readonly string text;
    private readonly double tStart;
    private readonly double tEnd;
    private readonly Typeface typeface;
    private readonly double fontSize;
    private double measuredWidth;
    private double measuredHeight;

    public Brush Foreground
    {
        get => (Brush)GetValue(ForegroundProperty);
        set => SetValue(ForegroundProperty, value);
    }

    internal MosaicFadeElement(string text, double tStart, double tEnd, Typeface typeface, double fontSize)
    {
        this.text = text;
        this.tStart = tStart;
        this.tEnd = tEnd;
        this.typeface = typeface;
        this.fontSize = fontSize;
        IsHitTestVisible = false;
        Focusable = false;
        SnapsToDevicePixels = true;
        UseLayoutRounding = true;
        RenderOptions.SetBitmapScalingMode(this, BitmapScalingMode.NearestNeighbor);
    }

    protected override Size MeasureOverride(Size availableSize)
    {
        var ppd = VisualTreeHelper.GetDpi(this).PixelsPerDip;
        var ft = CreateFormattedText(Brushes.White, ppd);
        measuredWidth = Math.Max(1.0, Math.Ceiling(ft.WidthIncludingTrailingWhitespace));
        measuredHeight = Math.Max(1.0, Math.Ceiling(ft.Height));
        TextBlock.SetBaselineOffset(this, ft.Baseline);
        return new Size(measuredWidth, measuredHeight);
    }

    protected override void OnRender(DrawingContext dc)
    {
        if (measuredWidth <= 0 || measuredHeight <= 0 || string.IsNullOrEmpty(text))
            return;
        var dpi = VisualTreeHelper.GetDpi(this);
        var scale = Math.Max(1.0, dpi.DpiScaleX);
        var color = Foreground is SolidColorBrush solid ? solid.Color : Colors.White;
        var key = new MosaicCacheKey(
            text,
            (int)Math.Round(tStart * 100),
            (int)Math.Round(tEnd * 100),
            color.ToArgbInt(),
            (int)Math.Round(scale * 100),
            (int)Math.Round(fontSize * 10));

        if (!BitmapCache.TryGetValue(key, out var bmp))
        {
            bmp = BuildMosaicBitmap(color, dpi.PixelsPerDip, scale);
            if (BitmapCache.Count >= 256)
                BitmapCache.Clear();
            BitmapCache[key] = bmp;
        }
        dc.DrawImage(bmp, new Rect(0, 0, measuredWidth, measuredHeight));
    }

    private FormattedText CreateFormattedText(Brush brush, double pixelsPerDip) =>
        new(
            text,
            CultureInfo.CurrentUICulture,
            FlowDirection.LeftToRight,
            typeface,
            fontSize,
            brush,
            pixelsPerDip);

    private BitmapSource BuildMosaicBitmap(Color color, double pixelsPerDip, double dpiScale)
    {
        var pxW = Math.Max(1, (int)Math.Ceiling(measuredWidth * dpiScale));
        var pxH = Math.Max(1, (int)Math.Ceiling(measuredHeight * dpiScale));
        var dpiX = 96.0 * dpiScale;

        var opaqueBrush = new SolidColorBrush(Color.FromRgb(color.R, color.G, color.B));
        opaqueBrush.Freeze();
        var ft = CreateFormattedText(opaqueBrush, pixelsPerDip);

        var visual = new DrawingVisual();
        using (var vdc = visual.RenderOpen())
            vdc.DrawText(ft, new Point(0, 0));

        var rtb = new RenderTargetBitmap(pxW, pxH, dpiX, dpiX, PixelFormats.Pbgra32);
        rtb.Render(visual);

        var stride = pxW * 4;
        var src = new byte[stride * pxH];
        rtb.CopyPixels(src, stride, 0);

        var dst = new byte[stride * pxH];
        var blockSteps = new[]
        {
            Math.Max(1, (int)Math.Round(1.0 * dpiScale)),
            Math.Max(2, (int)Math.Round(2.0 * dpiScale)),
            Math.Max(3, (int)Math.Round(3.0 * dpiScale)),
            Math.Max(4, (int)Math.Round(4.0 * dpiScale)),
            Math.Max(5, (int)Math.Round(5.0 * dpiScale)),
        };

        // Precompute cell averages per zone+cell so pixels inside a block share uniform mosaic color/alpha.
        var cachedBlockValues = new Dictionary<(int Zone, int CellX, int CellY), byte>();

        byte ComputeCellAlpha(int zone, int bw, int cx, int cy, double cellT)
        {
            var cellKey = (zone, cx, cy);
            if (cachedBlockValues.TryGetValue(cellKey, out var cached))
                return cached;

            var x0 = cx * bw;
            var y0 = cy * bw;
            var x1 = Math.Min(pxW, x0 + bw);
            var y1 = Math.Min(pxH, y0 + bw);
            var sumA = 0;
            var maxA = 0;
            var count = 0;
            for (var py = y0; py < y1; py++)
            {
                var rowOff = py * stride;
                for (var px = x0; px < x1; px++)
                {
                    var a = src[rowOff + px * 4 + 3];
                    sumA += a;
                    if (a > maxA)
                        maxA = a;
                    count++;
                }
            }

            byte result = 0;
            if (maxA > 0 && count > 0)
            {
                var drop = false;
                if (cellT > 0.82)
                {
                    var dropProb = (cellT - 0.82) / 0.18 * 0.62;
                    var hash = ((cx * 73856093) ^ (cy * 19349663)) & 0xFF;
                    drop = hash < (int)(dropProb * 255);
                }
                if (!drop)
                {
                    var avgA = (double)sumA / count;
                    var fade = FadeFactor(cellT);
                    var boosted = 0.72 * avgA + 0.28 * maxA;
                    result = (byte)Math.Clamp((int)Math.Round(boosted * fade), 0, 255);
                }
            }
            cachedBlockValues[cellKey] = result;
            return result;
        }

        for (var y = 0; y < pxH; y++)
        {
            var rowOff = y * stride;
            for (var x = 0; x < pxW; x++)
            {
                var u = (x + 0.5) / pxW;
                var t = Math.Clamp(tStart + (tEnd - tStart) * u, 0.0, 1.0);
                var zone = t < 0.16 ? 0 : (t < 0.36 ? 1 : (t < 0.58 ? 2 : (t < 0.80 ? 3 : 4)));
                var bw = blockSteps[zone];
                var cx = x / bw;
                var cy = y / bw;
                var cellCenterX = (cx + 0.5) * bw;
                var cellU = Math.Clamp(cellCenterX / pxW, 0.0, 1.0);
                var cellT = Math.Clamp(tStart + (tEnd - tStart) * cellU, 0.0, 1.0);
                var cellAlpha = zone == 0
                    ? (byte)Math.Clamp((int)Math.Round(src[rowOff + x * 4 + 3] * FadeFactor(t)), 0, 255)
                    : ComputeCellAlpha(zone, bw, cx, cy, cellT);

                if (cellAlpha == 0)
                    continue;
                var p = rowOff + x * 4;
                dst[p] = (byte)(color.B * cellAlpha / 255);
                dst[p + 1] = (byte)(color.G * cellAlpha / 255);
                dst[p + 2] = (byte)(color.R * cellAlpha / 255);
                dst[p + 3] = cellAlpha;
            }
        }

        var outBmp = new WriteableBitmap(pxW, pxH, dpiX, dpiX, PixelFormats.Pbgra32, null);
        outBmp.WritePixels(new Int32Rect(0, 0, pxW, pxH), dst, stride, 0);
        outBmp.Freeze();
        return outBmp;
    }

    private static double FadeFactor(double t)
    {
        if (t < 0.16)
            return 1.00 - (t / 0.16) * 0.12;
        if (t < 0.36)
            return 0.88 - ((t - 0.16) / 0.20) * 0.20;
        if (t < 0.58)
            return 0.68 - ((t - 0.36) / 0.22) * 0.22;
        if (t < 0.80)
            return 0.46 - ((t - 0.58) / 0.22) * 0.22;
        return Math.Max(0.05, 0.24 - ((t - 0.80) / 0.20) * 0.19);
    }

    private readonly record struct MosaicCacheKey(
        string Text,
        int T0,
        int T1,
        int ColorArgb,
        int ScalePct,
        int FontSizeDeci);
}

internal static class ColorExtensions
{
    internal static int ToArgbInt(this Color c) =>
        (c.A << 24) | (c.R << 16) | (c.G << 8) | c.B;
}
