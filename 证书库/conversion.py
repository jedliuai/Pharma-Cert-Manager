import argparse
import base64
import os
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import zipfile
from functools import lru_cache
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

import fitz


OFD = {"o": "http://www.ofdspec.org/2016"}
SOLID_OVERLAY = re.compile(
    rb"q\s+/Gs\d+ gs\s+0 0 0 RG\s+[\d.]+ w\s+q\s+0 [\d.]+ m\s+"
    rb"[\d.]+ [\d.]+ l\s+[\d.]+ 0 l\s+0 0 l\s+h\s+f\s+Q\s*\Z"
)


@lru_cache(maxsize=1)
def classpath():
    repo = Path.home() / ".m2" / "repository"
    groups = [
        ("org/ofdrw", "2.3.8", "converter core font gm graphics2d gv layout pkg reader"),
        ("org/apache/pdfbox", "2.0.27", "pdfbox fontbox"),
        ("com/itextpdf", "7.2.6", "commons io kernel layout font-asian"),
        ("commons-logging", "1.2", "commons-logging"),
        ("commons-io", "2.16.1", "commons-io"),
        ("commons-codec", "1.19.0", "commons-codec"),
        ("org/apache/commons", "1.28.0", "commons-compress"),
        ("org/apache/commons", "3.18.0", "commons-lang3"),
        ("net/lingala/zip4j", "2.11.3", "zip4j"),
        ("org/bouncycastle", "1.83", "bcprov-jdk18on bcpkix-jdk18on bcutil-jdk18on"),
        ("org/dom4j", "2.1.4", "dom4j"),
        ("jaxen", "1.2.0", "jaxen"),
        ("org/jetbrains", "21.0.1", "annotations"),
        ("org/apache/pdfbox", "3.0.3", "jbig2-imageio"),
        ("org/ujmp", "0.3.0", "ujmp-core"),
        ("org/apache/xmlgraphics", "1.19", "batik-all"),
        ("org/apache/xmlgraphics", "2.11", "xmlgraphics-commons"),
        ("xml-apis", "1.3.04", "xml-apis-ext"),
        ("org/slf4j", "1.7.36", "slf4j-api"),
        ("com/twelvemonkeys/imageio", "3.13.0", "imageio-core imageio-metadata imageio-tiff"),
        ("com/twelvemonkeys/common", "3.13.0", "common-image common-io common-lang"),
    ]
    jars = []
    for group, version, names in groups:
        for name in names.split():
            if group == "org/ofdrw":
                name = f"ofdrw-{name}"
            path = repo / group / name / version / f"{name}-{version}.jar"
            if not path.is_file():
                raise RuntimeError(f"缺少 OFD 转换依赖 {path.name}")
            jars.append(str(path))
    return os.pathsep.join(jars)


def convert_ofd(source, destination):
    java = shutil.which("java")
    if not java:
        raise RuntimeError("找不到 Java，无法转换 OFD")
    proc = subprocess.run(
        [java, "-Djava.awt.headless=true", "-cp", classpath(),
         str(Path(__file__).with_name("ConvertOfd.java")),
         *(base64.b64encode(str(path).encode()).decode() for path in (source, destination))],
        capture_output=True, timeout=180, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode or not destination.is_file():
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"OFD 转换失败 {detail[-1000:]}")
    restore_watermarks(source, destination)


def watermark_patterns(source):
    def xml(archive, path):
        return ElementTree.fromstring(archive.read(str(path).lstrip("/")))

    def relative(parent, path):
        return PurePosixPath(path.lstrip("/")) if path.startswith("/") else parent / path

    patterns = []
    with zipfile.ZipFile(source) as archive:
        for root in xml(archive, "OFD.xml").findall("o:DocBody/o:DocRoot", OFD):
            doc_path = PurePosixPath(root.text)
            document = xml(archive, doc_path)
            annotations = document.findtext("o:Annotations", namespaces=OFD)
            files = {}
            if annotations:
                index_path = relative(doc_path.parent, annotations)
                files = {
                    node.get("PageID"): relative(index_path.parent, node.findtext("o:FileLoc", namespaces=OFD))
                    for node in xml(archive, index_path).findall("o:Page", OFD)
                }
            for page in document.findall("o:Pages/o:Page", OFD):
                path = files.get(page.get("ID"))
                patterns.append([] if not path else xml(archive, path).findall(
                    ".//o:Annot[@Type='Watermark']/o:Appearance/o:PathObject/o:FillColor/o:Pattern", OFD
                ))
    return patterns


def restore_watermarks(source, destination):
    # OFDRW 2.3.8 paints this patterned annotation as an opaque black rectangle.
    # Replace the faulty PDF drawing with the text and geometry stored in the OFD.
    patterns = watermark_patterns(source)
    mm = 72 / 25.4
    with fitz.open(destination) as pdf:
        if len(pdf) != len(patterns):
            raise ValueError("OFD 和输出 PDF 的页数不一致")
        changed = False
        for page, layout in zip(pdf, patterns):
            if not layout:
                continue
            contents = page.get_contents()[-1]
            stream = pdf.xref_stream(contents)
            match = SOLID_OVERLAY.search(stream)
            if len(layout) != 1 or not match:
                raise ValueError("OFD 水印格式需要复核")
            pdf.update_stream(contents, stream[:match.start()] + b"Q\n")
            pattern = layout[0]
            width, height = (float(pattern.get(key)) * mm for key in ("Width", "Height"))
            if width < 10 or height < 10:
                raise ValueError("OFD 水印间距异常")
            for obj in pattern.findall("o:CellContent/o:TextObject", OFD):
                a, b, c, d, dx, dy = (float(v) for v in obj.get("CTM", "1 0 0 1 0 0").split())
                transform = fitz.Matrix(a, b, c, d, 0, 0)
                color = tuple(int(v) / 255 for v in obj.find("o:FillColor", OFD).get("Value").split())
                for column in range(-1, int(page.rect.width / width) + 1):
                    for row in range(-1, int(page.rect.height / height) + 1):
                        point = fitz.Point(column * width + dx * mm, row * height + dy * mm)
                        writer = fitz.TextWriter(page.rect)
                        for line in obj.findall("o:TextCode", OFD):
                            offset = fitz.Point(float(line.get("X")) * mm, float(line.get("Y")) * mm)
                            writer.append(point + offset, line.text or "", font=fitz.Font("china-s"),
                                          fontsize=float(obj.get("Size")) * mm)
                        writer.write_text(page, color=color, opacity=int(obj.get("Alpha", "255")) / 255,
                                          morph=(point, transform))
            changed = True
        for page in pdf:
            pix = page.get_pixmap(matrix=fitz.Matrix(0.12, 0.12), colorspace=fitz.csGRAY)
            if sum(pix.samples) / len(pix.samples) < 30:
                raise ValueError(f"OFD 转换第 {page.number + 1} 页渲染异常")
        if changed:
            pdf.saveIncr()


def main():
    parser = argparse.ArgumentParser(description="离线将 OFD 转换为 PDF")
    parser.add_argument("ofd", type=Path)
    parser.add_argument("pdf", type=Path)
    arguments = parser.parse_args()
    source = arguments.ofd.resolve()
    target = arguments.pdf.resolve()
    if source.suffix.lower() != ".ofd" or not source.is_file():
        parser.error("请输入可读的 OFD 文件")
    if target.suffix.lower() != ".pdf" or target.exists() or not target.parent.is_dir():
        parser.error("请选择现有目录中的新 PDF 文件名")
    with TemporaryDirectory(dir=target.parent) as workspace:
        output = Path(workspace) / "output.pdf"
        convert_ofd(source, output)
        output.rename(target)
    print(target)


if __name__ == "__main__":
    main()
