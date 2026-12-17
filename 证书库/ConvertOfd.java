import java.nio.file.Path;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import org.ofdrw.converter.export.PDFExporterIText;

class ConvertOfd {
    public static void main(String[] args) throws Exception {
        try (var exporter = new PDFExporterIText(path(args[0]), path(args[1]))) {
            exporter.export();
        }
    }

    private static Path path(String encoded) {
        return Path.of(new String(Base64.getDecoder().decode(encoded), StandardCharsets.UTF_8));
    }
}
