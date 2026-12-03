using System.Globalization;
using System.Text.Json;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Media;
using Avalonia.Media.TextFormatting;

namespace AsterLink.Linux.App;

/// <summary>
/// "No tofu" as a measurement (handoff_linux.md 8.5, L7-03): every character of the given strings is shaped exactly as the
/// window shapes text (the app's font chain, then the system's fallback through fontconfig). A glyph index of 0 is the font's
/// "missing glyph" box, which is what a user would see. The strings are the app's own copy (the design preview's texts.json),
/// so one window start checks every page. Reports the families that actually drew the text.
/// </summary>
internal static class GlyphCheck
{
    public static object Run(Application app, string file)
    {
        var strings = Read(file);
        var family = app.TryGetResource("AppFont", null, out var value) && value is FontFamily chain ? chain : FontFamily.Default;
        var typeface = new Typeface(family);
        var characters = new SortedSet<string>(StringComparer.Ordinal);
        foreach (var text in strings)
        {
            var e = StringInfo.GetTextElementEnumerator(text);
            while (e.MoveNext())
            {
                var element = (string)e.Current;
                if (element.All(char.IsWhiteSpace) || element.All(char.IsControl)) continue;
                characters.Add(element);
            }
        }
        var missing = new List<string>();
        var families = new SortedDictionary<string, int>(StringComparer.Ordinal);
        foreach (var element in characters)
        {
            using var layout = new TextLayout(element, typeface, 14, null);
            var drawn = true;
            foreach (var line in layout.TextLines)
            {
                foreach (var run in line.TextRuns)
                {
                    if (run is not ShapedTextRun shaped) continue;
                    var name = shaped.GlyphRun.GlyphTypeface.FamilyName;
                    families[name] = families.GetValueOrDefault(name) + 1;
                    foreach (var glyph in shaped.ShapedBuffer)
                        if (glyph.GlyphIndex == 0) drawn = false;
                }
            }
            if (!drawn) missing.Add($"{element} U+{char.ConvertToUtf32(element, 0):X4}");
        }
        return new
        {
            strings = strings.Count,
            characters = characters.Count,
            cjk = characters.Count(c => c.Length > 0 && c[0] is >= '　' and <= '鿿' or >= '＀' and <= '￯'),
            missing_count = missing.Count,
            missing = missing.Take(60).ToArray(),
            families,
        };
    }

    /// <summary>texts.json of the preview (scenario: [strings]), a JSON list of strings, or one string per line.</summary>
    private static List<string> Read(string file)
    {
        var raw = File.ReadAllText(file);
        var found = new HashSet<string>(StringComparer.Ordinal);
        try
        {
            using var document = JsonDocument.Parse(raw);
            void Walk(JsonElement element)
            {
                switch (element.ValueKind)
                {
                    case JsonValueKind.String: found.Add(element.GetString()!); break;
                    case JsonValueKind.Array: foreach (var item in element.EnumerateArray()) Walk(item); break;
                    case JsonValueKind.Object: foreach (var item in element.EnumerateObject()) Walk(item.Value); break;
                }
            }
            Walk(document.RootElement);
        }
        catch (JsonException)
        {
            foreach (var line in raw.Split('\n')) if (line.Trim().Length > 0) found.Add(line.Trim());
        }
        return [.. found.OrderBy(s => s, StringComparer.Ordinal)];
    }
}
