"""Skills built into Paperduck: listed with the user's skills and loaded the same way, but shipped and tested
with the app (tests/test_builtin_skills.py runs every helper script in a hidden Office instance). A user skill
folder with the same name overrides one, so update_skill and add_skill still work. load_skill writes a skill's
helper script to the scratch folder and its body names that exact path ({helpers})."""
from __future__ import annotations

from pathlib import Path

from src.tools.ai_tools import scratch_dir

WORD_HELPERS_PS = r"""# Paperduck word-docs helpers (written by load_skill). Dot-source after setting $doc.
# Every helper works on the global $doc (a Word Document) and returns the Range or Paragraph it made.

function WColor([string]$Hex) {
    # Word colours are BGR integers: '#A8482B' -> 0x2B48A8
    $h = $Hex.TrimStart('#')
    [int]('0x' + $h.Substring(4, 2)) * 65536 + [int]('0x' + $h.Substring(2, 2)) * 256 + [int]('0x' + $h.Substring(0, 2))
}

function Cm([double]$Value) { [single]($Value * 28.3465) }  # Word measures in points

# Add one paragraph at the end. Lines joined with "`v" stay one paragraph (one style, one border, tight leading).
# Options (all optional): font size color bold italic caps align(left|center|right|justify) before after
# line (exact leading in pt) left right first (indents in cm) spacing (letter spacing in pt) keep (keep with next)
function Add-Para([string]$Text, [hashtable]$o = @{}) {
    $r = $doc.Content
    $r.Collapse(0)
    $r.InsertAfter($Text)
    $r.InsertParagraphAfter()
    $f = $r.Font
    $f.Name = if ($o.font) { [string]$o.font } else { 'Georgia' }
    $f.Size = [single]$(if ($o.size) { $o.size } else { 11 })
    $f.Color = WColor $(if ($o.color) { $o.color } else { '#1A1A1A' })
    $f.Bold = [int][bool]$o.bold
    $f.Italic = [int][bool]$o.italic
    $f.SmallCaps = [int][bool]$o.caps
    $f.Spacing = [single]$(if ($o.spacing) { $o.spacing } else { 0 })
    $p = $r.ParagraphFormat
    $p.Alignment = @{ left = 0; center = 1; right = 2; justify = 3 }[$(if ($o.align) { $o.align } else { 'left' })]
    $p.SpaceBefore = [single]$(if ($o.before) { $o.before } else { 0 })
    $p.SpaceAfter = [single]$(if ($null -ne $o.after) { $o.after } else { 6 })
    if ($o.line) { $p.LineSpacingRule = 4; $p.LineSpacing = [single]$o.line } else { $p.LineSpacingRule = 0 }
    $p.LeftIndent = Cm $(if ($o.left) { $o.left } else { 0 })
    $p.RightIndent = Cm $(if ($o.right) { $o.right } else { 0 })
    $p.FirstLineIndent = Cm $(if ($o.first) { $o.first } else { 0 })
    $p.KeepWithNext = $(if ($o.keep) { -1 } else { 0 })  # Word refuses 1 here: true is -1
    $r.Borders.Enable = 0
    $r.Shading.BackgroundPatternColor = -16777216  # automatic: no fill carried over from the paragraph before
    $r
}

# A line on one side of a paragraph Range: side top|left|bottom|right, width in eighths of a point (4 6 8 12 18 24)
function Set-Rule($Range, [string]$Side, [string]$Hex, [int]$Width = 8, [double]$GapPt = 4) {
    $b = $Range.ParagraphFormat.Borders.Item(@{ top = -1; left = -2; bottom = -3; right = -4 }[$Side])
    $b.LineStyle = 1; $b.LineWidth = $Width; $b.Color = WColor $Hex
    $d = $Range.ParagraphFormat.Borders
    if ($Side -eq 'left') { $d.DistanceFromLeft = [int]$GapPt } elseif ($Side -eq 'right') { $d.DistanceFromRight = [int]$GapPt }
    elseif ($Side -eq 'top') { $d.DistanceFromTop = [int]$GapPt } else { $d.DistanceFromBottom = [int]$GapPt }
}

# A colour band behind a paragraph Range with $PadPt of colour around the text (borders in the band colour,
# which Word fills with the shading). Indents on the paragraph move the band's edges.
function Set-Band($Range, [string]$Hex, [int]$PadPt = 14) {
    $pf = $Range.ParagraphFormat
    $pf.Shading.BackgroundPatternColor = WColor $Hex
    foreach ($side in -1, -2, -3, -4) {
        $b = $pf.Borders.Item($side); $b.LineStyle = 1; $b.LineWidth = 4; $b.Color = WColor $Hex
    }
    $pf.Borders.DistanceFromTop = $PadPt; $pf.Borders.DistanceFromBottom = $PadPt
    $pf.Borders.DistanceFromLeft = $PadPt; $pf.Borders.DistanceFromRight = $PadPt
}

# Start a new page that is also a new section, so it can have its own margins and columns
function New-Section([double]$Left = 2.5, [double]$Right = 2.5, [double]$Top = 2.5, [double]$Bottom = 2.5, [int]$Columns = 1) {
    $r = $doc.Content; $r.Collapse(0); $r.InsertBreak(2)  # wdSectionBreakNextPage
    $s = $doc.Sections.Item($doc.Sections.Count)
    Set-Margins $s $Left $Right $Top $Bottom
    $s.PageSetup.TextColumns.SetCount($Columns)
    $s
}

function Set-Margins($Section, [double]$Left, [double]$Right, [double]$Top, [double]$Bottom) {
    $ps = $Section.PageSetup
    $ps.LeftMargin = Cm $Left; $ps.RightMargin = Cm $Right; $ps.TopMargin = Cm $Top; $ps.BottomMargin = Cm $Bottom
}

# A borderless grid for cards or columns of short items; fill cells with Set-Cell
function Add-Grid([int]$Rows, [int]$Cols) {
    $r = $doc.Content; $r.Collapse(0)
    $t = $doc.Tables.Add($r, $Rows, $Cols)
    $t.Borders.Enable = 0
    $t.TopPadding = Cm 0.2; $t.BottomPadding = Cm 0.4
    $doc.Content.InsertParagraphAfter()
    $t
}

function Set-Cell($Table, [int]$Row, [int]$Col, [string]$Text, [hashtable]$o = @{}) {
    $r = $Table.Cell($Row, $Col).Range
    $r.Text = $Text
    $r.Font.Name = if ($o.font) { [string]$o.font } else { 'Georgia' }
    $r.Font.Size = [single]$(if ($o.size) { $o.size } else { 11 })
    $r.Font.Color = WColor $(if ($o.color) { $o.color } else { '#1A1A1A' })
    $r.Font.Bold = [int][bool]$o.bold
    $r.Font.Italic = [int][bool]$o.italic
    $r.ParagraphFormat.Alignment = @{ left = 0; center = 1; right = 2; justify = 3 }[$(if ($o.align) { $o.align } else { 'left' })]
    $r.ParagraphFormat.SpaceAfter = [single]$(if ($null -ne $o.after) { $o.after } else { 4 })
    if ($o.fill) { $Table.Cell($Row, $Col).Shading.BackgroundPatternColor = WColor $o.fill }
    $r
}

# Embed a local PNG/JPG image inline (aspect ratio locked) at $WidthCm wide
function Add-Image([string]$Path, [double]$WidthCm = 15, [string]$Align = 'center', [double]$AfterPt = 8) {
    $r = $doc.Content
    $r.Collapse(0)
    $shape = $doc.InlineShapes.AddPicture([string]$Path, $false, $true, $r)
    $shape.LockAspectRatio = -1
    $shape.Width = Cm $WidthCm
    $p = $shape.Range.ParagraphFormat
    $p.Alignment = @{ left = 0; center = 1; right = 2 }[$Align]
    $p.SpaceAfter = [single]$AfterPt
    $doc.Content.InsertParagraphAfter()
    $shape
}

# Save as .docx (path must be a plain "..." string, not a Join-Path result) and report what a reader can check
function Save-Doc([string]$Path) {
    # A rebuild saving over the last run's result, still open in Word, would fail "already open elsewhere":
    # close exactly that document (found by its file in Word's running table), never a whole Word.
    if ((Test-Path -LiteralPath $Path) -and $doc.FullName -ne $Path) {
        $locked = try { [IO.File]::Open($Path, 'Open', 'ReadWrite', 'None').Close(); $false } catch { $true }
        if ($locked) {
            try { [Runtime.InteropServices.Marshal]::BindToMoniker($Path).Close([ref]0) } catch { }
        }
    }
    $doc.SaveAs2([string]$Path, 16)  # wdFormatDocumentDefault
    "Saved $Path : $($doc.ComputeStatistics(2)) pages, $($doc.Sections.Count) sections, $($doc.Tables.Count) tables"
}
"""

WORD_DOCS = r"""Building a Word document is one script, one preview, at most two fix passes. Do not write raw COM for paragraphs,
rules, bands, sections or grids: dot-source the tested helpers, so the first run works.

## 1. The script skeleton (run_powershell)
```
$ErrorActionPreference = 'Stop'
$word = New-Object -ComObject Word.Application; $word.Visible = $true
$doc = $word.Documents.Add()          # or: $doc = $word.Documents.Open("C:\full\path.docx")
. "{helpers}"
Set-Margins $doc.Sections.Item(1) 3 3 6 3                     # cm: left right top bottom
$null = Add-Para 'POEMS' @{ font='Segoe UI'; size=9; color='#A8482B'; bold=1; spacing=3; align='center'; after=18 }
$h = Add-Para 'Tide Tables' @{ size=28; caps=1; after=24; right=9 }
Set-Rule $h 'bottom' '#A8482B' 8 6                            # short rule under a title (right indent sets its length)
$s = New-Section 4 3 3 3                                      # new page with its own margins (and columns: 6th arg)
$poem = Add-Para ("line one`vline two`vline three") @{ size=11; line=20; left=0.6 }
Set-Rule $poem 'left' '#A8482B' 12 10                         # one unbroken rule down the whole stanza
$band = Add-Para 'III  /  HAIKU' @{ font='Segoe UI'; size=9; color='#F4EFE6'; bold=1; spacing=3 }
Set-Band $band '#1F2A2E' 14                                   # dark band with 14 pt padding
$g = Add-Grid 3 2; $null = Set-Cell $g 1 1 "01`vLow tide." @{ size=10; fill='#F4EFE6' }
$null = Add-Image "C:\path\to\image.png" 15 'center' 8        # inline image, width in cm
Save-Doc "C:\Users\me\Documents\Poems.docx"
```
Add-Para options: font size color bold italic caps align(left|center|right|justify) before after (pt) line (exact
leading, pt) left right first (indents, cm) spacing (letter spacing, pt) keep (keep with next).
Set-Cell also takes align and fill='#hex'.

## 2. Word traps (the Office ones in the system prompt apply too)
- Save-Doc closes the last run's copy of the same file before saving over it, so a rebuild needs no clean-up.
  Never stop a Word process: that closes the user's own documents too.
- Formatting lives on `Range.Font` and `Range.ParagraphFormat`. There is no `.Space` on a border and no
  `SpaceAfter` on PageSetup. `if` used as a value needs `$( )` and a cast: `[single]$(if ($x) { 1 } else { 0 })`.
- A drop cap is set on the Paragraph, not its Range: `$p.DropCap.Enable(); $p.DropCap.LinesToDrop = 3`.
- Poem lines: join them with "`v" (line break) inside one paragraph. Separate paragraphs per line break borders,
  leading and keep-together.

## 3. Check with preview_document, not the window
Save, then call preview_document on the file once: every page in one image. Do not page through Word with
screen_map. Fix everything you see in ONE script (open the saved file, change, save), preview once more, stop.
Number cards in reading order (left to right, then down), not down the columns.
"""

SLIDE_HELPERS_PS = r"""# Paperduck slides helpers (written by load_skill). Dot-source after setting $deck (a PowerPoint Presentation).
# Positions and sizes are points: a 16:9 deck is 960 x 540. Every helper returns the Slide or Shape it made.

function PColor([string]$Hex) {
    # Office colours are BGR integers: '#A8482B' -> 0x2B48A8
    $h = $Hex.TrimStart('#')
    [int]('0x' + $h.Substring(4, 2)) * 65536 + [int]('0x' + $h.Substring(2, 2)) * 256 + [int]('0x' + $h.Substring(0, 2))
}

# x and width of column $i (1-based) of $n across the slide, inside $Margin with $Gap between: @(x, w)
function Col([int]$i, [int]$n, [double]$Margin = 60, [double]$Gap = 24) {
    $w = ($deck.PageSetup.SlideWidth - 2 * $Margin - ($n - 1) * $Gap) / $n
    @([single]($Margin + ($i - 1) * ($w + $Gap)), [single]$w)
}

# A blank slide at the end with a solid background
function Add-Slide([string]$Bg = '#FFFFFF') {
    $s = $deck.Slides.Add($deck.Slides.Count + 1, 12)  # ppLayoutBlank
    $s.FollowMasterBackground = 0
    $s.Background.Fill.Solid()
    $s.Background.Fill.ForeColor.RGB = PColor $Bg
    $s
}

# A text box with exact type. Lines joined with "`r" are paragraphs. Options: font size color bold italic caps
# align(left|center|right) valign(top|middle|bottom) spacing (letter spacing, pt) line (line spacing, multiple) after (pt)
function Add-Text($Slide, [string]$Text, [double]$X, [double]$Y, [double]$W, [double]$H, [hashtable]$o = @{}) {
    $sh = $Slide.Shapes.AddTextbox(1, $X, $Y, $W, $H)
    $tf = $sh.TextFrame2
    $tf.AutoSize = 0; $tf.WordWrap = -1
    $tf.MarginLeft = 0; $tf.MarginRight = 0; $tf.MarginTop = 0; $tf.MarginBottom = 0
    $tf.VerticalAnchor = @{ top = 1; middle = 3; bottom = 4 }[$(if ($o.valign) { $o.valign } else { 'top' })]
    $tf.TextRange.Text = $Text
    $f = $tf.TextRange.Font
    $f.Name = if ($o.font) { [string]$o.font } else { 'Segoe UI' }
    $f.Size = [single]$(if ($o.size) { $o.size } else { 18 })
    $f.Fill.ForeColor.RGB = PColor $(if ($o.color) { $o.color } else { '#1A1A1A' })
    $f.Bold = [int][bool]$o.bold * -1
    $f.Italic = [int][bool]$o.italic * -1
    if ($o.caps) { $f.Allcaps = -1 }
    if ($o.spacing) { $f.Spacing = [single]$o.spacing }
    $p = $tf.TextRange.ParagraphFormat
    $p.Alignment = @{ left = 1; center = 2; right = 3 }[$(if ($o.align) { $o.align } else { 'left' })]
    if ($o.line) { $p.SpaceWithin = [single]$o.line }
    if ($o.after) { $p.SpaceAfter = [single]$o.after }
    $sh
}

# A rectangle (or rounded: @{ radius = 0.1 }) filled with $Fill; @{ line = '#hex'; weight = 1 } adds an outline
function Add-Box($Slide, [double]$X, [double]$Y, [double]$W, [double]$H, [string]$Fill, [hashtable]$o = @{}) {
    $sh = $Slide.Shapes.AddShape($(if ($o.radius) { 5 } else { 1 }), $X, $Y, $W, $H)
    if ($o.radius) { $sh.Adjustments.Item(1) = [single]$o.radius }
    if ($Fill) { $sh.Fill.Solid(); $sh.Fill.ForeColor.RGB = PColor $Fill } else { $sh.Fill.Visible = 0 }
    if ($o.line) { $sh.Line.ForeColor.RGB = PColor $o.line; $sh.Line.Weight = [single]$(if ($o.weight) { $o.weight } else { 1 }) }
    else { $sh.Line.Visible = 0 }
    $sh.Shadow.Visible = 0
    $sh
}

# A thin straight line (connectors, rules)
function Add-Line($Slide, [double]$X1, [double]$Y1, [double]$X2, [double]$Y2, [string]$Hex = '#1A1A1A', [double]$Weight = 1) {
    $sh = $Slide.Shapes.AddLine($X1, $Y1, $X2, $Y2)
    $sh.Line.ForeColor.RGB = PColor $Hex
    $sh.Line.Weight = [single]$Weight
    $sh
}

# A picture at ($X, $Y), $W wide, height kept in proportion
function Add-Image($Slide, [string]$Path, [double]$X, [double]$Y, [double]$W) {
    $sh = $Slide.Shapes.AddPicture([string]$Path, 0, -1, $X, $Y)
    $sh.LockAspectRatio = -1
    $sh.Width = [single]$W
    $sh
}

# Save as .pptx (a plain "..." path, not a Join-Path result) and report what a reader can check
function Save-Deck([string]$Path) {
    $deck.SaveAs([string]$Path, 24)  # ppSaveAsOpenXMLPresentation
    "Saved $Path : $($deck.Slides.Count) slides, $($deck.PageSetup.SlideWidth) x $($deck.PageSetup.SlideHeight) pt"
}
"""

SLIDES = r"""Building a deck is one script, one preview, at most two fix passes. Do not write raw COM for slides, text,
boxes or lines: dot-source the tested helpers, so the first run works. Positions are points (16:9 is 960 x 540).

## 1. The script skeleton (run_powershell)
```
$ErrorActionPreference = 'Stop'
$ppt = New-Object -ComObject PowerPoint.Application   # ONE shared instance: the user's open decks live here too
$deck = $ppt.Presentations.Add(-1)                     # or: $deck = $ppt.Presentations.Open("C:\full\path.pptx")
. "{helpers}"
$deck.PageSetup.SlideWidth = 960; $deck.PageSetup.SlideHeight = 540
$s = Add-Slide '#F4EFE6'
$null = Add-Text $s 'RISK  /  WEEK 7' 60 70 400 20 @{ size=11; color='#A8482B'; bold=1; spacing=3 }
$null = Add-Text $s 'Managing project risk' 60 100 600 80 @{ font='Georgia'; size=48; color='#1A2B33' }
$null = Add-Line $s 60 200 160 200 '#A8482B' 2
foreach ($i in 1..3) {
    $c = Col $i 3                                      # x and width of column i of 3, 60 pt margins, 24 pt gaps
    $null = Add-Box $s $c[0] 260 $c[1] 180 '#FFFFFF' @{ line='#D8D0C2'; weight=0.75 }
    $null = Add-Text $s "Identify`rList what could go wrong." ($c[0]+20) 280 ($c[1]-40) 140 @{ size=16; line=1.2 }
}
Save-Deck "C:\Users\me\Documents\Risk.pptx"
```
Add-Text options: font size color bold italic caps align(left|center|right) valign(top|middle|bottom) spacing
(letter spacing, pt) line (line spacing, multiple) after (pt). "`r" starts a new paragraph. Add-Box: @{ radius=0.15 }
for rounded corners, @{ line='#hex'; weight=1 } for an outline. Add-Image $s "C:\pic.png" x y width.

## 2. Traps
- Never call $ppt.Quit() on the shared instance while other decks are open (it closes the user's work). Leave the
  finished deck open for the user, or $deck.Close() a scratch one.
- Shapes are placed by numbers, so derive them from a grid (Col, fixed margins, a baseline y per row), never by
  eye. Keep 60 pt margins clear on every slide.
- Text boxes do not grow: a box too small for its text spills over the next shape. Give it room, or cut words.
- Body text at least 16 pt (20 when projected), titles at least 2.5x the body. One idea per slide.

## 3. Check with preview_document
Save, then preview_document on the .pptx: every slide in one image. Fix everything you see in ONE script
(open the saved deck, change, save), preview once more, stop.
"""

SHEET_HELPERS_PS = r"""# Paperduck excel-sheets helpers (written by load_skill). Dot-source after setting $book (an Excel Workbook).
# Every helper takes a Worksheet or Range and returns the Range or Chart it made. Return a Range from your own
# function as ,$range: PowerShell otherwise unrolls it into single cells.

function XColor([string]$Hex) {
    # Office colours are BGR integers: '#A8482B' -> 0x2B48A8
    $h = $Hex.TrimStart('#')
    [int]('0x' + $h.Substring(4, 2)) * 65536 + [int]('0x' + $h.Substring(2, 2)) * 256 + [int]('0x' + $h.Substring(0, 2))
}

# Write rows (an array of arrays, the first usually the header) in one call from $TopLeft; returns the whole Range
function Set-Table($Sheet, [object[]]$Rows, [string]$TopLeft = 'A1') {
    $cols = ($Rows | ForEach-Object { @($_).Count } | Measure-Object -Maximum).Maximum
    $data = New-Object 'object[,]' $Rows.Count, $cols
    for ($r = 0; $r -lt $Rows.Count; $r++) { $row = @($Rows[$r]); for ($c = 0; $c -lt $row.Count; $c++) { $data[$r, $c] = $row[$c] } }
    $start = $Sheet.Range($TopLeft)
    $range = $start.Resize($Rows.Count, $cols)
    $range.Value2 = $data
    ,$range  # the comma keeps PowerShell from unrolling the Range into cells
}

# Font, fill and layout on a Range. Options: font size color bold italic fill align(left|center|right) wrap
# format (number format, e.g. '#,##0' '0.0%' 'yyyy-mm-dd' '"RM "#,##0.00') border (hex, thin line under each row)
function Set-Style($Range, [hashtable]$o = @{}) {
    if ($o.font) { $Range.Font.Name = [string]$o.font }
    if ($o.size) { $Range.Font.Size = [single]$o.size }
    if ($o.color) { $Range.Font.Color = XColor $o.color }
    if ($null -ne $o.bold) { $Range.Font.Bold = [bool]$o.bold }
    if ($null -ne $o.italic) { $Range.Font.Italic = [bool]$o.italic }
    if ($o.fill) { $Range.Interior.Color = XColor $o.fill }
    if ($o.align) { $Range.HorizontalAlignment = @{ left = -4131; center = -4108; right = -4152 }[$o.align] }
    if ($null -ne $o.wrap) { $Range.WrapText = [bool]$o.wrap }
    if ($o.format) { $Range.NumberFormat = [string]$o.format }
    if ($o.border) { $b = $Range.Borders.Item(12); $b.LineStyle = 1; $b.Weight = 2; $b.Color = XColor $o.border  # inside horizontal
        $b = $Range.Borders.Item(9); $b.LineStyle = 1; $b.Weight = 2; $b.Color = XColor $o.border }  # bottom edge
    $Range.VerticalAlignment = -4108
    ,$Range
}

# Column widths in characters: Set-Widths $sheet @{ A = 14; B = 36 }; no table: autofit every used column
function Set-Widths($Sheet, [hashtable]$Widths = @{}) {
    if ($Widths.Count -eq 0) { $null = $Sheet.UsedRange.Columns.AutoFit(); return }
    foreach ($k in $Widths.Keys) { $Sheet.Columns.Item([string]$k).ColumnWidth = [double]$Widths[$k] }
}

# Every other row of $Range tinted $Hex (a rule, so it stays right after sorting)
function Add-Banding($Range, [string]$Hex) {
    $fc = $Range.FormatConditions.Add(2, 0, '=MOD(ROW(),2)=0')  # xlExpression
    $fc.Interior.Color = XColor $Hex
    $fc.StopIfTrue = $false  # or data bars and other rules on banded rows never draw
    ,$Range
}

# In-cell bars for a numeric column, measured from zero; use a light tint so the numbers stay readable
function Add-DataBars($Range, [string]$Hex) {
    $db = $Range.FormatConditions.AddDatabar()
    $db.BarColor.Color = XColor $Hex
    $db.BarFillType = 0  # solid
    $db.MinPoint.Modify(0, 0)  # xlConditionValueNumber 0: the smallest value still gets a bar
    ,$Range
}

# A chart of $Data (header row included) at ($X, $Y) points, $W x $H. Types: column 51, bar 57, line 4,
# pie 5, scatter -4169. Options: title color (series fill) legend (show it) gridlines (keep them)
function Add-Chart($Sheet, $Data, [int]$Type, [double]$X, [double]$Y, [double]$W, [double]$H, [hashtable]$o = @{}) {
    $ch = $Sheet.Shapes.AddChart2(-1, $Type, $X, $Y, $W, $H).Chart
    $ch.SetSourceData($Data)
    $ch.HasTitle = [bool]$o.title
    if ($o.title) { $ch.ChartTitle.Text = [string]$o.title }
    $ch.HasLegend = [bool]$o.legend
    if ($o.color -and $Type -ne 5) {
        $s = $ch.SeriesCollection(1); $s.Format.Fill.ForeColor.RGB = XColor $o.color; $s.Format.Line.ForeColor.RGB = XColor $o.color
    }
    if (-not $o.gridlines -and $Type -ne 5) { $ch.Axes(2).HasMajorGridlines = $false }
    $ch
}

# Print setup so the sheet prints (and previews) on whole pages: fit to $Wide pages across, optional landscape
function Set-Print($Sheet, [int]$Wide = 1, [switch]$Landscape) {
    $ps = $Sheet.PageSetup
    $ps.Zoom = $false; $ps.FitToPagesWide = $Wide; $ps.FitToPagesTall = $false
    if ($Landscape) { $ps.Orientation = 2 }
    $ps.CenterHorizontally = $true
}

# Save as .xlsx (a plain "..." path, not a Join-Path result) and report what a reader can check
function Save-Book([string]$Path) {
    # As Save-Doc: close exactly the last run's copy of this file if an Excel still holds it, never a whole Excel
    if ((Test-Path -LiteralPath $Path) -and $book.FullName -ne $Path) {
        $locked = try { [IO.File]::Open($Path, 'Open', 'ReadWrite', 'None').Close(); $false } catch { $true }
        if ($locked) {
            try { [Runtime.InteropServices.Marshal]::BindToMoniker($Path).Close($false) } catch { }
        }
    }
    $alerts = $book.Application.DisplayAlerts
    $book.Application.DisplayAlerts = $false  # else saving over the old file waits on a hidden "Replace it?" box
    try { $book.SaveAs([string]$Path, 51) } finally { $book.Application.DisplayAlerts = $alerts }  # xlOpenXMLWorkbook
    "Saved $Path : $($book.Worksheets.Count) sheets, used range $($book.Worksheets.Item(1).UsedRange.Address(0, 0))"
}
"""

EXCEL_SHEETS = r"""Building a workbook is one script, one preview, at most two fix passes. Do not write cells one by one or style
with raw COM: dot-source the tested helpers.

## 1. The script skeleton (run_powershell)
```
$ErrorActionPreference = 'Stop'
$xl = New-Object -ComObject Excel.Application; $xl.Visible = $true   # its own instance
$book = $xl.Workbooks.Add()                                          # or: $book = $xl.Workbooks.Open("C:\full\path.xlsx")
. "{helpers}"
$sh = $book.Worksheets.Item(1); $sh.Name = 'Sales'
$t = Set-Table $sh @(@('Region','Units','Revenue','Growth'), @('North',1200,18450.5,0.12), @('South',860,12010,-0.03)) 'B2'
$null = Set-Style $t @{ font='Segoe UI'; size=10; color='#1A2B33'; border='#D8D0C2' }
$null = Set-Style $t.Rows.Item(1) @{ bold=1; fill='#1F2A2E'; color='#F4EFE6' }
$null = Set-Style $sh.Range('D3:D4') @{ format='"RM "#,##0.00' }
$null = Set-Style $sh.Range('E3:E4') @{ format='0.0%' }
$null = Add-Banding $sh.Range('B3:E4') '#F4EFE6'
$null = Add-DataBars $sh.Range('C3:C4') '#E9C9BD'                   # a light tint keeps the numbers readable
Set-Widths $sh @{ A=3; B=14; C=12; D=16; E=10 }
$null = Add-Chart $sh $sh.Range('B2:C4') 51 20 100 360 200 @{ title='Units by region'; color='#A8482B' }
Set-Print $sh 1 -Landscape
Save-Book "C:\Users\me\Documents\Sales.xlsx"
```
Set-Style options: font size color bold italic fill align(left|center|right) wrap format border. Chart types:
column 51, bar 57, line 4, pie 5, scatter -4169; options title color legend gridlines.

## 2. Traps
- An Excel Range returned from your own function unrolls into single cells: return it as ,$range.
- Write a whole table with one Set-Table (cell-by-cell COM is very slow). Put numbers and dates in as numbers
  ([datetime] for dates), never as text, or formats, sorting and charts break. Formulas: $sh.Range('C7').Formula = '=SUM(C3:C6)'.
- One rule colour per meaning: header fill, one accent for charts and bars, a pale band. No rainbow series.
- Quit only an instance you started hidden; a visible workbook is the user's result, leave it open.
- Save-Book closes the last run's copy of the same file before saving over it, so a rebuild needs no clean-up.

## 3. Check with preview_document
Set-Print first (so the sheet fits one page wide), save, then preview_document on the .xlsx. Fix everything you
see in ONE script, preview once more, stop.
"""

# name -> (description for the system prompt, body, helper script, its file name)
DESIGN_HELPERS_PS = r"""# Paperduck visual-design geometry helpers (written by load_skill). Dot-source in run_powershell.
# Emits exact [[x,y],...] JSON waypoints for mouse_path and [x,y,w,h] layout slot boxes.

function New-CirclePoints([double]$Cx, [double]$Cy, [double]$Rx, [double]$Ry = 0, [int]$Steps = 32) {
    if ($Ry -le 0) { $Ry = $Rx }
    $pts = for ($i = 0; $i -le $Steps; $i++) {
        $a = 2.0 * [math]::PI * $i / $Steps
        ,@([int][math]::Round($Cx + $Rx * [math]::Cos($a)), [int][math]::Round($Cy + $Ry * [math]::Sin($a)))
    }
    "[" + (($pts | ForEach-Object { "[$($_[0]),$($_[1])]" }) -join ",") + "]"
}

function New-ArcPoints([double]$Cx, [double]$Cy, [double]$Rx, [double]$Ry, [double]$StartDeg, [double]$EndDeg, [int]$Steps = 24) {
    if ($Ry -le 0) { $Ry = $Rx }
    $pts = for ($i = 0; $i -le $Steps; $i++) {
        $deg = $StartDeg + ($EndDeg - $StartDeg) * $i / $Steps
        $a = $deg * [math]::PI / 180.0
        ,@([int][math]::Round($Cx + $Rx * [math]::Cos($a)), [int][math]::Round($Cy + $Ry * [math]::Sin($a)))
    }
    "[" + (($pts | ForEach-Object { "[$($_[0]),$($_[1])]" }) -join ",") + "]"
}

function New-BezierPoints([double]$X0, [double]$Y0, [double]$X1, [double]$Y1, [double]$X2, [double]$Y2, [double]$X3, [double]$Y3, [int]$Steps = 20) {
    $pts = for ($i = 0; $i -le $Steps; $i++) {
        $t = $i / [double]$Steps
        $u = 1.0 - $t
        $x = $u*$u*$u*$X0 + 3*$u*$u*$t*$X1 + 3*$u*$t*$t*$X2 + $t*$t*$t*$X3
        $y = $u*$u*$u*$Y0 + 3*$u*$u*$t*$Y1 + 3*$u*$t*$t*$Y2 + $t*$t*$t*$Y3
        ,@([int][math]::Round($x), [int][math]::Round($y))
    }
    "[" + (($pts | ForEach-Object { "[$($_[0]),$($_[1])]" }) -join ",") + "]"
}

function New-RectPoints([double]$X, [double]$Y, [double]$W, [double]$H) {
    $x0 = [int][math]::Round($X); $y0 = [int][math]::Round($Y)
    $x1 = [int][math]::Round($X + $W); $y1 = [int][math]::Round($Y + $H)
    $pts = @(@($x0, $y0), @($x1, $y0), @($x1, $y1), @($x0, $y1), @($x0, $y0))
    "[" + (($pts | ForEach-Object { "[$($_[0]),$($_[1])]" }) -join ",") + "]"
}

function New-GridSlots([double]$X, [double]$Y, [double]$W, [double]$H, [int]$Cols, [int]$Rows, [double]$Margin = 20, [double]$Gap = 16) {
    $cw = ($W - 2 * $Margin - ($Cols - 1) * $Gap) / [math]::Max(1, $Cols)
    $ch = ($H - 2 * $Margin - ($Rows - 1) * $Gap) / [math]::Max(1, $Rows)
    $slots = @()
    for ($r = 0; $r -lt $Rows; $r++) {
        for ($c = 0; $c -lt $Cols; $c++) {
            $sx = [int][math]::Round($X + $Margin + $c * ($cw + $Gap))
            $sy = [int][math]::Round($Y + $Margin + $r * ($ch + $Gap))
            $slots += ,@($sx, $sy, [int][math]::Round($cw), [int][math]::Round($ch))
        }
    }
    "[" + (($slots | ForEach-Object { "[$($_[0]),$($_[1]),$($_[2]),$($_[3])]" }) -join ",") + "]"
}
"""

VISUAL_DESIGN = r"""Visual design, illustration and painting workflow (app-agnostic: Paint, Krita, Photoshop, Figma, Inkscape, Blender, slides, whiteboards).

## 1. Execution hierarchy (pick the highest precision tier that reaches the target)
1. Native file / scripting API first (SVG, HTML/CSS, Python `bpy`, PowerShell COM, app scripts).
2. Numeric inspector fields (`X`, `Y`, `W`, `H`, `#RRGGBB`, font size) and keyboard shortcuts (`Ctrl+K`, tool keys, `Ctrl+Z`) second.
3. Computed `mouse_path` and modifier `mouse_drag` (`shift` for straight lines / locked aspect ratio, `ctrl`/`alt` per app) third: dot-source the geometry helpers in `run_powershell` instead of eyeballing coordinates:
```
. "{helpers}"
New-CirclePoints 640 360 120 120 32
New-BezierPoints 400 450 520 300 740 300 860 450 24
New-GridSlots 120 140 1000 600 3 2 24 16
```

## 2. Four-phase coarse-to-fine workflow
1. **Calibrate Workspace**: Call `screen_map(annotate=True)` to locate the canvas box, active tool/state tags, zoom (set to Fit or 100%), Undo (`Ctrl+Z`), and color picker. Use `mouse_hover(id=...)` to read tooltips on any unlabeled `[Icon]` controls before clicking them.
2. **Spatial Blueprint**: Before making the first mark, commit the canvas rect, safe margins, focal grid, 3 to 5 `#RRGGBB` palette colors (verify text/foreground contrast with `calculate("contrast('#fg', '#bg')")`), and back-to-front layer order (`Background -> Base Color Blocking -> Mid Forms -> Details/Text -> Highlights`).
3. **Atomic Undo-Safe Execution**: Work one logical layer/group per step and check with `peek_region(region=..., diff=True)` or `sample_colors`. Strict undo rule: if any stroke, drag, or resize lands off-target, press `Ctrl+Z` immediately before retrying (never paint over mistakes). If an action reports `0 pixels changed`, check window focus, active tool, and selected color before repeating.
4. **Squint Test + Fresh Critic Sub-Agent**: Run `peek_region(region=..., grayscale=True)` to judge tonal/value hierarchy and silhouette clarity (and `layout_check` for text/card layouts). For major deliverables, save/capture a clean view and `spawn_agent` as a fresh read-only Critic (`view_image`) to score composition, alignment, contrast, and stray artifacts and list the top 3 pixel-level fixes; apply one focused polish pass and stop.
"""

DEBUGGING = r"""Debugging a failure without guessing.

## 1. Reproduce before reading code
- Run the exact failing command (run_tests, or run_command for the project's own runner) and copy the first real
  error line, not the last one.
- Confirm it fails the same way twice. A flaky failure needs a repeat loop (five runs) before any fix.
- If it only fails inside an app, capture its console or log and read that; never infer the cause from a screenshot.

## 2. Locate, do not rewrite
- file_outline, read_symbol and find_references for the functions on the stack and every caller.
- Read the traceback bottom-up: the deepest frame in the project is the suspect, not the library line below it.
- State one hypothesis and the cheapest test for it. Change one thing at a time and keep the result of each test.
- When it used to work, bisect: git log --oneline -- <file>, git diff, then a temporary log at the boundary.

## 3. Fix the cause
- Prefer the smallest edit at the point where the wrong value is made over a guard at the call site.
- Update every caller and any test whose expectation encoded the old behaviour.
- Keep types honest: None/undefined, empty list, 0, "", timezone, encoding, integer division.

## 4. Verify and report
- run_tests on the narrowest target first, then the whole suite. A fix with a red suite is not a fix.
- Add or update one test that would have caught exactly this failure.
- Answer shape: the cause in the first sentence, then the fix, then the command that proves it.

## Traps seen most often
off-by-one in ranges and slices; mutable default arguments; a local module shadowing a library name (json.py,
test.py); running the wrong interpreter (print sys.executable); Windows paths differing only by case or separator;
CRLF mixed with LF; utf-8 vs cp1252; float equality; stale caches; async work never awaited; a bare except hiding
the real error.
"""

CODE_REVIEW = r"""Reviewing code or a diff for correctness, not style.

## First pass: behaviour
1. Read the diff and the functions it touches (file_outline, read_symbol, find_references), not the diff alone.
2. Trace every changed value: where it comes from, what can be None or empty, what the caller assumes.
3. Hunt for: an unhandled error path, a file/process/handle left open, shared state or a race, an unbounded loop or
   growth, a silent except, a wrong default, a missing await, a list or dict mutated through another name.
4. Check the edges: empty, one item, very large, duplicate, unicode, timezone, negative, concurrent.
5. Check security: a secret in a log or error message, path traversal, a command built by string concatenation,
   TLS verification disabled, permissive CORS or file permissions.

## Second pass: cost
- Give the time and space complexity of each changed loop or query in Big-O, and name the input size that matters.
- Call out an N+1 query, a nested scan over the same collection, string concatenation in a loop, or a full sort
  where a heap or a top-k would do.
- Separate what was measured from what was estimated.

## Report
- Severity order: breaks (wrong result, crash, data loss), then risks, then cost, then style.
- Each finding: file and line, what goes wrong, a concrete input that triggers it, the smallest fix.
- Propose the smallest diff; do not rewrite the file around the change. Say plainly when nothing is wrong.
"""

DSA_COACH = r"""Designing, explaining or checking an algorithm or data structure.

## 1. Pin the constraints
Input size and value range, time limit, memory limit, sorted or not, duplicates, online or offline, expected
output. The constraints choose the algorithm; when they are missing, say which assumption you are using.

## 2. Move from brute force to the target
State the brute force and its complexity, then name the waste being removed: repeated work (memoisation, DP,
prefix sums), search over sorted data (binary search), order (sort, heap), connectivity (BFS/DFS, union-find),
contiguous ranges (two pointers, sliding window), lookups (hash map/set).

## 3. Prove the invariant
Write the loop invariant or the recurrence in one line each, then trace the sample in three to five steps and one
edge case (empty, one element, duplicates, negative numbers, a cycle).

## 4. Report
- Exact time and space complexity.
- A short, runnable implementation in the project's language, with the tests from the trace.
- Trade-offs when a second approach is close (memory vs time, recursion depth vs an explicit stack).
- Run the sample with run_python or run_tests; never claim a result the code did not print.

## Patterns worth naming
two pointers, sliding window, prefix sums, binary search on the answer, heap for top-k, monotonic stack, union-find,
BFS/DFS on grids and graphs, topological sort, DP over index plus state, interval sorting, backtracking with
pruning, trie, bitset. Name the one that fits and why, rather than listing several.
"""

BUILTIN = {
    "word-docs": ("Load before building or styling a Word document through COM: tested helper functions, the COM "
                  "traps that waste runs, and the build, preview, fix loop", WORD_DOCS, WORD_HELPERS_PS,
                  "word_helpers.ps1"),
    "slides": ("Load before building or styling a PowerPoint deck through COM: tested helpers for slides, text, "
               "boxes, lines and a column grid, and the build, preview, fix loop", SLIDES, SLIDE_HELPERS_PS,
               "slide_helpers.ps1"),
    "excel-sheets": ("Load before building or styling an Excel workbook through COM: tested helpers for tables, "
                     "number formats, banding, data bars, charts and print setup, and the build, preview, fix loop",
                     EXCEL_SHEETS, SHEET_HELPERS_PS, "sheet_helpers.ps1"),
    "visual-design": ("Load before visual design, layout, illustration or painting on screen: execution hierarchy, "
                      "geometry helpers for mouse_path, coarse-to-fine workflow, undo discipline and critic review",
                      VISUAL_DESIGN, DESIGN_HELPERS_PS, "design_helpers.ps1"),
    "debugging": ("Load when a test, build, program or page fails and the cause is not obvious: reproduce, locate, "
                  "fix the cause, verify, and the traps that cost the most time", DEBUGGING),
    "code-review": ("Load when reviewing a diff, a pull request or a file: correctness and edge cases first, then "
                    "cost and complexity, reported by severity", CODE_REVIEW),
    "dsa-coach": ("Load when designing, explaining or checking an algorithm or data structure: constraints, brute "
                  "force to target, invariant and trace, exact complexity, runnable code", DSA_COACH),
}


def helpers_path(name: str) -> Path:
    """A built-in skill's helper script in the scratch folder, (re)written when missing or out of date.

    A skill without a helper script returns an empty path; its body never names `{helpers}`."""
    entry = BUILTIN[name]
    script = entry[2] if len(entry) > 2 else ""
    file_name = entry[3] if len(entry) > 3 else ""
    if not script or not file_name:
        return Path()
    path = scratch_dir() / file_name
    try:
        if not path.is_file() or path.read_text(encoding="utf-8-sig") != script:
            path.write_text(script, encoding="utf-8-sig")  # BOM: Windows PowerShell 5.1 reads UTF-8 then
    except OSError:
        pass  # the body still names the path; the model's run reports the real error
    return path


def builtin_body(name: str) -> str | None:
    """A built-in skill's instructions, or None when there is no such built-in skill."""
    if name not in BUILTIN:
        return None
    return BUILTIN[name][1].replace("{helpers}", str(helpers_path(name))).strip()
