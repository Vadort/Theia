"""Fiches XML d'un paquet IMF (SMPTE ST 2067) ou DCP (SMPTE ST 429) : liste de lecture (CPL), liste des fichiers et de leurs
empreintes (PKL), index (ASSETMAP, VOLINDEX). La CPL d'un IMF décrit chaque piste avec les valeurs lues dans son MXF."""
from __future__ import annotations

import base64
import hashlib
import os
import uuid
from datetime import datetime, timezone
from xml.sax.saxutils import escape

CREATOR = "Theia"
R0, R1, R2 = ("http://www.smpte-ra.org/reg/395/2014/13/1/aaf", "http://www.smpte-ra.org/reg/335/2012", "http://www.smpte-ra.org/reg/2003/2012")
HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'


def _hash(path: str) -> str:
    h = hashlib.sha1(usedforsecurity=False)                      # imposé par les normes 429-8 et 2067-2
    with open(path, "rb") as f:
        while chunk := f.read(4 * 1024 ** 2):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode()


def _date(step: dict) -> str:
    return step.get("date") or datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _write(folder: str, name: str, text: str) -> str:
    with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
        f.write(HEAD + text)
    return name


def _urn(value: str | None = None) -> str:
    return f"urn:uuid:{value or uuid.uuid4()}"


# --- Lecture des descripteurs d'un MXF ---------------------------------------------------------------------------------

def mxf_sets(path: str) -> list[tuple[str, dict[str, bytes]]]:
    """Métadonnées d'en-tête : [(clé du jeu, {clé de l'élément (8 derniers octets) : valeur})]."""
    with open(path, "rb") as f:
        data = f.read(4 * 1024 ** 2)
    at, primer, out = 0, {}, []
    while at < len(data) - 20 and data[at:at + 4] == b"\x06\x0e\x2b\x34":
        key, length = data[at:at + 16], data[at + 16]
        at += 17
        if length & 0x80:
            n = length & 0x7F
            length, at = int.from_bytes(data[at:at + n], "big"), at + n
        value, at = data[at:at + length], at + length
        if key.hex().startswith("060e2b34020501010d010201010501"):
            primer = {value[p:p + 2]: value[p + 10:p + 18].hex() for p in range(8, len(value) - 17, 18)}
        elif key[4:6] == b"\x02\x53":
            items, p = {}, 0
            while p + 4 <= len(value):
                n = int.from_bytes(value[p + 2:p + 4], "big")
                items[primer.get(value[p:p + 2], "")] = value[p + 4:p + 4 + n]
                p += 4 + n
            out.append((key.hex()[-8:], items))
        elif out and key[4:6] == b"\x02\x05":                     # partition suivante : en-tête terminé
            break
    return out


def _u(v: bytes) -> str: return str(int.from_bytes(v, "big"))
def _s(v: bytes) -> str: return str(int.from_bytes(v, "big", signed=True))
def _ratio(v: bytes) -> str: return f"{int.from_bytes(v[:4], 'big', signed=True)}/{int.from_bytes(v[4:8], 'big', signed=True)}"
def _ul(v: bytes) -> str: return "urn:smpte:ul:" + ".".join(v.hex()[i:i + 8] for i in range(0, 32, 8))
def _id(v: bytes) -> str: return "urn:uuid:" + str(uuid.UUID(bytes=v))
def _text(v: bytes) -> str: return escape(v.decode("utf-16-be").rstrip("\0"))
def _ascii(v: bytes) -> str: return escape(v.decode("ascii", "replace").rstrip("\0"))
def _hex(v: bytes) -> str: return v.hex()
def _layout(v: bytes) -> str: return ("FullFrame", "SeparateFields", "OneField", "MixedFields", "SegmentedFrame")[v[0]]
def _siting(v: bytes) -> str: return {0: "CoSiting", 4: "Rec601"}.get(v[0], "UnknownSiting")
def _lines(v: bytes) -> str: return "".join(f"<r2:Int32>{_s(v[p:p + 4])}</r2:Int32>" for p in range(8, len(v), 4))


def _sizing(v: bytes) -> str:
    return "".join(f"<r2:J2KComponentSizing><r2:Ssiz>{v[p]}</r2:Ssiz><r2:XRSiz>{v[p + 1]}</r2:XRSiz><r2:YRSiz>{v[p + 2]}</r2:YRSiz>"
                   "</r2:J2KComponentSizing>" for p in range(8, len(v), 3))


def _j2c(v: bytes) -> str:
    names = {"Y": "CompLuma", "U": "CompColorDifferenceU", "V": "CompColorDifferenceV", "R": "CompRed", "G": "CompGreen", "B": "CompBlue"}
    return "".join(f"<r2:RGBAComponent><r2:Code>{names.get(chr(v[p]), 'CompNull') if v[p] else 'CompNull'}</r2:Code>"
                   f"<r2:ComponentSize>{v[p + 1]}</r2:ComponentSize></r2:RGBAComponent>" for p in range(0, len(v) - 1, 2))


# Élément du registre SMPTE → (nom RegXML, conversion).
ELEMENTS = {
    "0101150200000000": ("InstanceID", _id), "0601010401020000": ("ContainerFormat", _ul), "0406010100000000": ("SampleRate", _ratio),
    "0601010305000000": ("LinkedTrackID", _u), "0406010200000000": ("EssenceLength", _s),
    "0402030101010000": ("AudioSampleRate", _ratio), "0402010104000000": ("ChannelCount", _u), "0402030304000000": ("QuantizationBits", _u),
    "0402010105000000": ("ChannelAssignment", _ul), "0402030201000000": ("BlockAlign", _u), "0402030305000000": ("AverageBytesPerSecond", _u),
    "0103070105000000": ("MCALinkID", _id), "0103070101000000": ("MCALabelDictionaryID", _ul), "0103070102000000": ("MCATagSymbol", _text),
    "0103070103000000": ("MCATagName", _text), "0301010203150000": ("RFC5646SpokenLanguage", _ascii), "0105100000000000": ("MCATitle", _text),
    "0105110000000000": ("MCATitleVersion", _text), "0302010220000000": ("MCAAudioContentKind", _text),
    "0302010221000000": ("MCAAudioElementKind", _text), "0103040a00000000": ("MCAChannelID", _u), "0103070106000000": ("SoundfieldGroupLinkID", _id),
    "0401010101000000": ("ImageAspectRatio", _ratio), "0401030104000000": ("FrameLayout", _layout), "0401020101010200": ("TransferCharacteristic", _ul),
    "0401020101030100": ("CodingEquations", _ul), "0401020101060100": ("ColorPrimaries", _ul), "0401030207000000": ("DisplayF2Offset", _s),
    "0401060100000000": ("PictureCompression", _ul), "0401050202000000": ("StoredWidth", _u), "0401050201000000": ("StoredHeight", _u),
    "0401050108000000": ("SampledWidth", _u), "0401050107000000": ("SampledHeight", _u), "0401050109000000": ("SampledXOffset", _s),
    "040105010a000000": ("SampledYOffset", _s), "040105010c000000": ("DisplayWidth", _u), "040105010b000000": ("DisplayHeight", _u),
    "040105010d000000": ("DisplayXOffset", _s), "040105010e000000": ("DisplayYOffset", _s), "0401030205000000": ("VideoLineMap", _lines),
    "0418010400000000": ("PaddingBits", _s), "040105030a000000": ("ComponentDepth", _u),
    "0401050105000000": ("HorizontalSubsampling", _u), "0401050110000000": ("VerticalSubsampling", _u), "0401050106000000": ("ColorSiting", _siting),
    "0401050303000000": ("BlackRefLevel", _u), "0401050304000000": ("WhiteRefLevel", _u), "0401050305000000": ("ColorRange", _u),
    "0401060301000000": ("Rsiz", _u), "0401060302000000": ("Xsiz", _u), "0401060303000000": ("Ysiz", _u), "0401060304000000": ("XOsiz", _u),
    "0401060305000000": ("YOsiz", _u), "0401060306000000": ("XTsiz", _u), "0401060307000000": ("YTsiz", _u), "0401060308000000": ("XTOsiz", _u),
    "0401060309000000": ("YTOsiz", _u), "040106030a000000": ("Csiz", _u), "040106030b000000": ("PictureComponentSizing", _sizing),
    "040106030c000000": ("CodingStyleDefault", _hex), "040106030d000000": ("QuantizationDefault", _hex), "040106030e000000": ("J2CLayout", _j2c),
}
SETS = {"01012800": "CDCIDescriptor", "01014800": "WAVEPCMDescriptor", "01015a00": "JPEG2000SubDescriptor",
        "01016b00": "AudioChannelLabelSubDescriptor", "01016c00": "SoundfieldGroupLabelSubDescriptor"}
SUBDESCRIPTORS = "0601010406100000"


def descriptor(path: str) -> str:
    """Descripteur de l'essence d'un MXF, en RegXML (SMPTE ST 2001-1), tel que la CPL d'un IMF doit le reprendre."""
    sets = mxf_sets(path)
    by_id = {items.get("0101150200000000"): (key, items) for key, items in sets}

    def render(key: str, items: dict) -> str:
        body = ""
        for element, value in items.items():
            if element == SUBDESCRIPTORS:
                ids = [value[p:p + 16] for p in range(8, len(value), 16)]
                body += "<r1:SubDescriptors>" + "".join(render(*by_id[i]) for i in ids if i in by_id and by_id[i][0] in SETS) + "</r1:SubDescriptors>"
            elif element in ELEMENTS:
                name, convert = ELEMENTS[element]
                body += f"<r1:{name}>{convert(value)}</r1:{name}>"
        return f"<r0:{SETS[key]}>{body}</r0:{SETS[key]}>"
    main = next(((k, i) for k, i in sets if k in ("01012800", "01014800")), None)
    if main is None:
        raise ValueError("descripteur du MXF introuvable")
    return render(*main).replace(">", f' xmlns:r0="{R0}" xmlns:r1="{R1}" xmlns:r2="{R2}">', 1)


# --- Paquets -----------------------------------------------------------------------------------------------------------

def _index(folder: str, step: dict, cpl_id: str, cpl: str, tracks: list[tuple[str, str]], pkl_ns: str, imf: bool) -> None:
    """PKL (empreinte et taille de chaque fichier), ASSETMAP et VOLINDEX."""
    pkl_id, title = str(uuid.uuid4()), escape(step["title"])
    common = f"<IssueDate>{_date(step)}</IssueDate><Issuer>{escape(step['issuer'])}</Issuer><Creator>{CREATOR}</Creator>"
    algo = '<HashAlgorithm Algorithm="http://www.w3.org/2000/09/xmldsig#sha1"/>' if imf else ""
    assets, chunks = "", ""
    for ident, name in [*tracks, (cpl_id, cpl)]:
        path = os.path.join(folder, name)
        size = os.path.getsize(path)
        kind = "text/xml" if name == cpl else "application/mxf"
        assets += (f"<Asset><Id>{_urn(ident)}</Id><Hash>{_hash(path)}</Hash><Size>{size}</Size><Type>{kind}</Type>"
                   f"<OriginalFileName>{name}</OriginalFileName>{algo}</Asset>")
        chunks += f"<Asset><Id>{_urn(ident)}</Id><ChunkList><Chunk><Path>{name}</Path><VolumeIndex>1</VolumeIndex><Offset>0</Offset><Length>{size}</Length></Chunk></ChunkList></Asset>"
    pkl = _write(folder, f"PKL_{pkl_id}.xml", f'<PackingList xmlns="{pkl_ns}"><Id>{_urn(pkl_id)}</Id><AnnotationText>{title}</AnnotationText>{common}'
                 f"<AssetList>{assets}</AssetList></PackingList>\n")
    size = os.path.getsize(os.path.join(folder, pkl))
    chunks = (f"<Asset><Id>{_urn(pkl_id)}</Id><PackingList>true</PackingList><ChunkList><Chunk><Path>{pkl}</Path><VolumeIndex>1</VolumeIndex>"
              f"<Offset>0</Offset><Length>{size}</Length></Chunk></ChunkList></Asset>") + chunks
    am = "http://www.smpte-ra.org/schemas/429-9/2007/AM"
    _write(folder, "ASSETMAP.xml", f'<AssetMap xmlns="{am}"><Id>{_urn()}</Id><AnnotationText>{title}</AnnotationText><Creator>{CREATOR}</Creator>'
           f"<VolumeCount>1</VolumeCount><IssueDate>{_date(step)}</IssueDate><Issuer>{escape(step['issuer'])}</Issuer><AssetList>{chunks}</AssetList></AssetMap>\n")
    _write(folder, "VOLINDEX.xml", f'<VolumeIndex xmlns="{am}"><Index>1</Index></VolumeIndex>\n')


def dcp(step: dict, folder: str) -> None:
    cpl_id, title, fps, n = str(uuid.uuid4()), escape(step["title"]), step["rate"][0], step["frames"]
    span = f"<EditRate>{fps} 1</EditRate><IntrinsicDuration>{n}</IntrinsicDuration><EntryPoint>0</EntryPoint><Duration>{n}</Duration>"
    v, a = f"{step['video']}.mxf", f"{step['audio']}.mxf"
    cpl = _write(folder, f"CPL_{cpl_id}.xml", f'''<CompositionPlaylist xmlns="http://www.smpte-ra.org/schemas/429-7/2006/CPL"><Id>{_urn(cpl_id)}</Id>\
<AnnotationText>{title}</AnnotationText><IssueDate>{_date(step)}</IssueDate><Issuer>{escape(step["issuer"])}</Issuer><Creator>{CREATOR}</Creator>\
<ContentTitleText>{title}</ContentTitleText><ContentKind>{step["kind_of"]}</ContentKind><ContentVersion><Id>{_urn()}</Id><LabelText>{title}</LabelText></ContentVersion>\
<RatingList/><ReelList><Reel><Id>{_urn()}</Id><AssetList><MainPicture><Id>{_urn(step["video"])}</Id>{span}<Hash>{_hash(os.path.join(folder, v))}</Hash>\
<FrameRate>{fps} 1</FrameRate><ScreenAspectRatio>{step["size"][0]} {step["size"][1]}</ScreenAspectRatio></MainPicture>\
<MainSound><Id>{_urn(step["audio"])}</Id>{span}<Hash>{_hash(os.path.join(folder, a))}</Hash><Language>{escape(step["language"])}</Language></MainSound>\
</AssetList></Reel></ReelList></CompositionPlaylist>\n''')
    _index(folder, step, cpl_id, cpl, [(step["video"], v), (step["audio"], a)], "http://www.smpte-ra.org/schemas/429-8/2007/PKL", False)


def imf(step: dict, folder: str) -> None:
    cpl_id, title, (num, den), n = str(uuid.uuid4()), escape(step["title"]), step["rate"], step["frames"]
    v, a = f"{step['video']}.mxf", f"{step['audio']}.mxf"
    sources = {name: str(uuid.uuid4()) for name in (v, a)}
    essences = "".join(f"<EssenceDescriptor><Id>{_urn(sources[name])}</Id>{descriptor(os.path.join(folder, name))}</EssenceDescriptor>" for name in (v, a))
    samples = round(n * 48000 * den / num)

    def sequence(tag: str, ident: str, name: str, rate: str, length: int) -> str:
        return (f'<cc:{tag}><Id>{_urn()}</Id><TrackId>{_urn()}</TrackId><ResourceList><Resource xsi:type="TrackFileResourceType"><Id>{_urn()}</Id>'
                f"<EditRate>{rate}</EditRate><IntrinsicDuration>{length}</IntrinsicDuration><EntryPoint>0</EntryPoint><SourceDuration>{length}</SourceDuration>"
                f"<SourceEncoding>{_urn(sources[name])}</SourceEncoding><TrackFileId>{_urn(ident)}</TrackFileId></Resource></ResourceList></cc:{tag}>")
    tc, drop = step.get("tc") or "00:00:00:00", ";" in (step.get("tc") or "")
    cpl = _write(folder, f"CPL_{cpl_id}.xml", f'''<CompositionPlaylist xmlns="http://www.smpte-ra.org/schemas/2067-3/2016" \
xmlns:cc="http://www.smpte-ra.org/schemas/2067-2/2016" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><Id>{_urn(cpl_id)}</Id>\
<Annotation>{title}</Annotation><IssueDate>{_date(step)}</IssueDate><Issuer>{escape(step["issuer"])}</Issuer><Creator>{CREATOR}</Creator>\
<ContentTitle>{title}</ContentTitle><ContentKind>{step["kind_of"]}</ContentKind><EssenceDescriptorList>{essences}</EssenceDescriptorList>\
<CompositionTimecode><TimecodeDropFrame>{int(drop)}</TimecodeDropFrame><TimecodeRate>{round(num / den)}</TimecodeRate><TimecodeStartAddress>{tc}</TimecodeStartAddress></CompositionTimecode>\
<EditRate>{num} {den}</EditRate><ExtensionProperties><cc:ApplicationIdentification>http://www.smpte-ra.org/schemas/2067-21/2016</cc:ApplicationIdentification></ExtensionProperties>\
<SegmentList><Segment><Id>{_urn()}</Id><SequenceList>{sequence("MainImageSequence", step["video"], v, f"{num} {den}", n)}\
{sequence("MainAudioSequence", step["audio"], a, "48000 1", samples)}</SequenceList></Segment></SegmentList></CompositionPlaylist>\n''')
    _index(folder, step, cpl_id, cpl, [(step["video"], v), (step["audio"], a)], "http://www.smpte-ra.org/schemas/2067-2/2016/PKL", True)
