"""Render a bounded set of pen strokes inside the Crystal note template."""
from hashlib import sha256
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
from rest_framework import serializers


def note_revision(order):
    # Changes to billing status and route assignments do not edit the document.
    fields = (order.pk, order.order_id, order.confirmed_at.isoformat(),
              order.quotation_id, order.quotation.updated_at.isoformat())
    return sha256(repr(fields).encode()).hexdigest()


class SignatureSerializer(serializers.Serializer):
    revision = serializers.RegexField(r"^[0-9a-f]{64}$")
    name = serializers.CharField(max_length=100)
    strokes = serializers.JSONField()

    def validate_name(self, name):
        return " ".join(name.split())

    def validate_strokes(self, strokes):
        error = serializers.ValidationError("Traza una firma válida en el recuadro.")
        if not isinstance(strokes, list) or not 1 <= len(strokes) <= 100:
            raise error
        count = 0
        for stroke in strokes:
            if not isinstance(stroke, list) or not stroke:
                raise error
            count += len(stroke)
            if count > 6000:
                raise error
            for point in stroke:
                if (not isinstance(point, list) or len(point) != 2
                        or any(type(v) is not int for v in point)
                        or not 0 <= point[0] <= 1110 or not 0 <= point[1] <= 600):
                    raise error
        if not any(max(max(axis) - min(axis) for axis in zip(*stroke)) >= 20 for stroke in strokes):
            raise error
        return strokes


def signature_png(name, strokes):
    ink = "#19294d"
    pad = Image.new("RGBA", (1111, 601))
    pen = ImageDraw.Draw(pad)
    for stroke in strokes:
        pen.line([tuple(p) for p in stroke], fill=ink, width=6, joint="curve")
    mark = pad.crop(pad.getbbox())
    mark.thumbnail((990, 242), Image.Resampling.LANCZOS)
    image = Image.new("RGBA", (1080, 324))
    image.paste(mark, ((1080 - mark.width) // 2, (242 - mark.height) // 2))
    for font_name in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "LiberationSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(font_name, 48)
            break
        except OSError:
            continue
    else:
        font = ImageFont.load_default(size=48)
    label = Image.new("RGBA", (int(font.getlength(name)) + 24, 78))
    ImageDraw.Draw(label).text((10, 4), name, font=font, fill=ink)
    label.thumbnail((1030, 78), Image.Resampling.LANCZOS)
    image.paste(label, ((1080 - label.width) // 2, 242 + (78 - label.height) // 2))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


# Two-cell anchor I67:K71 in Nota.xlsx, directly above the I72 label.
_ANCHOR = b"""<xdr:twoCellAnchor editAs="twoCell">
<xdr:from><xdr:col>8</xdr:col><xdr:colOff>42000</xdr:colOff><xdr:row>66</xdr:row><xdr:rowOff>26000</xdr:rowOff></xdr:from>
<xdr:to><xdr:col>10</xdr:col><xdr:colOff>730000</xdr:colOff><xdr:row>71</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>
<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="650001" name="Firma del cliente"/><xdr:cNvPicPr/></xdr:nvPicPr>
<xdr:blipFill><a:blip xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="rIdFirma"/>
<a:stretch><a:fillRect/></a:stretch></xdr:blipFill>
<xdr:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:pic>
<xdr:clientData/></xdr:twoCellAnchor>"""
_RELATION = (b'<Relationship Id="rIdFirma" Type="http://schemas.openxmlformats.org/'
             b'officeDocument/2006/relationships/image" Target="../media/firma.png"/>')


def add_signature(parts, png):
    for path, closing, element in (
        ("xl/drawings/drawing1.xml", b"</xdr:wsDr>", _ANCHOR),
        ("xl/drawings/_rels/drawing1.xml.rels", b"</Relationships>", _RELATION),
    ):
        data = parts.get(path, b"")
        if data.count(closing) != 1 or b"rIdFirma" in data:
            raise ValueError("La plantilla no admite la firma.")
        parts[path] = data.replace(closing, element + closing)
    parts["xl/media/firma.png"] = png
