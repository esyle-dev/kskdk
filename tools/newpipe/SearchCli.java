import org.schabi.newpipe.extractor.InfoItem;
import org.schabi.newpipe.extractor.ListExtractor;
import org.schabi.newpipe.extractor.NewPipe;
import org.schabi.newpipe.extractor.StreamingService;
import org.schabi.newpipe.extractor.downloader.Downloader;
import org.schabi.newpipe.extractor.downloader.Request;
import org.schabi.newpipe.extractor.downloader.Response;
import org.schabi.newpipe.extractor.exceptions.ReCaptchaException;
import org.schabi.newpipe.extractor.linkhandler.SearchQueryHandler;
import org.schabi.newpipe.extractor.localization.ContentCountry;
import org.schabi.newpipe.extractor.localization.Localization;
import org.schabi.newpipe.extractor.search.SearchExtractor;
import org.schabi.newpipe.extractor.stream.StreamInfoItem;
import org.schabi.newpipe.extractor.Image;

import java.io.BufferedReader;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.GZIPInputStream;

public final class SearchCli {
    private static final String UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:153.0) Gecko/20100101 Firefox/153.0";
    private static final Pattern VIDEO_ID = Pattern.compile("(?:v=|/shorts/|youtu\\.be/)([A-Za-z0-9_-]{11})");

    static final class SimpleDownloader extends Downloader {
        private static byte[] readAll(InputStream in) throws IOException {
            if (in == null) return new byte[0];
            try (InputStream src = in; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
                byte[] buf = new byte[16384];
                int n;
                while ((n = src.read(buf)) >= 0) out.write(buf, 0, n);
                return out.toByteArray();
            }
        }

        @Override
        public Response execute(final Request request) throws IOException, ReCaptchaException {
            HttpURLConnection conn = (HttpURLConnection) new URL(request.url()).openConnection();
            conn.setInstanceFollowRedirects(true);
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(15000);
            conn.setRequestProperty("User-Agent", UA);
            conn.setRequestProperty("Accept-Encoding", "gzip");
            if (request.headers() != null) {
                for (Map.Entry<String, List<String>> e : request.headers().entrySet()) {
                    String name = e.getKey();
                    if (name == null || e.getValue() == null) continue;
                    String lower = name.toLowerCase(Locale.ROOT);
                    if (lower.equals("host") || lower.equals("content-length") || lower.equals("connection")
                            || lower.equals("accept-encoding") || lower.equals("user-agent")) continue;
                    for (String value : e.getValue()) {
                        if (value != null) {
                            try { conn.setRequestProperty(name, value); } catch (IllegalArgumentException ignored) {}
                        }
                    }
                }
            }
            String method = request.httpMethod() == null ? "GET" : request.httpMethod().toUpperCase(Locale.ROOT);
            byte[] data = request.dataToSend();
            if (data != null && data.length > 0) {
                conn.setDoOutput(true);
                conn.setRequestMethod(method);
                conn.getOutputStream().write(data);
            } else {
                conn.setRequestMethod(method);
            }
            int status = conn.getResponseCode();
            if (status == 429) {
                throw new ReCaptchaException("reCaptcha Challenge requested", request.url());
            }
            InputStream raw = status >= 400 ? conn.getErrorStream() : conn.getInputStream();
            byte[] body = readAll(raw);
            String encoding = conn.getContentEncoding();
            if (encoding != null && encoding.toLowerCase(Locale.ROOT).contains("gzip") && body.length > 2) {
                try (GZIPInputStream gz = new GZIPInputStream(new ByteArrayInputStream(body))) {
                    body = readAll(gz);
                } catch (IOException ignored) {}
            }
            Map<String, List<String>> headers = new HashMap<>();
            Map<String, List<String>> fields = conn.getHeaderFields();
            if (fields != null) {
                for (Map.Entry<String, List<String>> e : fields.entrySet()) {
                    if (e.getKey() == null) continue;
                    headers.put(e.getKey(), new ArrayList<>(e.getValue()));
                }
            }
            String text = new String(body, StandardCharsets.UTF_8);
            return new Response(status, conn.getResponseMessage() == null ? "" : conn.getResponseMessage(),
                    headers, text, request.url());
        }
    }

    private static String esc(String value) {
        if (value == null) return "";
        StringBuilder sb = new StringBuilder(value.length() + 8);
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) sb.append(String.format("\\u%04x", (int) c));
                    else sb.append(c);
            }
        }
        return sb.toString();
    }

    private static String videoId(String url) {
        if (url == null) return "";
        Matcher m = VIDEO_ID.matcher(url);
        if (m.find()) return m.group(1);
        return "";
    }

    private static String searchJson(StreamingService service, String query, int limit) {
        try {
            SearchQueryHandler handler = service.getSearchQHFactory().fromQuery(query, List.of("music_songs"), "");
            SearchExtractor extractor = service.getSearchExtractor(handler);
            extractor.fetchPage();
            ListExtractor.InfoItemsPage<InfoItem> page = extractor.getInitialPage();
            List<InfoItem> items = page.getItems();
            if (items == null) items = new ArrayList<>();
            StringBuilder out = new StringBuilder();
            out.append("{\"items\":[");
            int count = 0;
            for (InfoItem item : items) {
                if (!(item instanceof StreamInfoItem)) continue;
                StreamInfoItem stream = (StreamInfoItem) item;
                String vid = videoId(stream.getUrl());
                if (vid.isEmpty()) continue;
                if (count > 0) out.append(',');
                String thumb = "";
                if (stream.getThumbnails() != null && !stream.getThumbnails().isEmpty()) {
                    Image img = stream.getThumbnails().get(stream.getThumbnails().size() - 1);
                    thumb = img.getUrl();
                }
                out.append("{\"id\":\"").append(esc(vid)).append("\",");
                out.append("\"title\":\"").append(esc(stream.getName())).append("\",");
                out.append("\"uploader\":\"").append(esc(stream.getUploaderName())).append("\",");
                out.append("\"duration\":").append(Math.max(0L, stream.getDuration())).append(',');
                out.append("\"thumbnail\":\"").append(esc(thumb)).append("\"}");
                count++;
                if (count >= limit) break;
            }
            out.append("]}");
            return out.toString();
        } catch (Throwable e) {
            String msg = e.getMessage() == null ? e.getClass().getName() : e.getMessage();
            return "{\"error\":\"" + esc(msg) + "\",\"items\":[]}";
        }
    }

    public static void main(String[] args) throws Exception {
        boolean serve = args.length > 0 && "--serve".equals(args[0]);
        NewPipe.init(new SimpleDownloader(), new Localization("ru", "RU"), new ContentCountry("RU"));
        StreamingService service = NewPipe.getService("YouTube");
        if (serve) {
            // Прогреваем JIT/сеть до сигнала готовности, чтобы первый
            // пользовательский запрос не ждал первичную инициализацию.
            searchJson(service, "music", 1);
            System.out.println("{\"ready\":true}");
            System.out.flush();
            BufferedReader reader = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            String line;
            while ((line = reader.readLine()) != null) {
                line = line.trim();
                if (line.isEmpty()) continue;
                if (line.equals("--quit")) break;
                String query = "";
                int limit = 20;
                try {
                    String[] parts = line.split("\t", 2);
                    query = new String(Base64.getDecoder().decode(parts[0]), StandardCharsets.UTF_8);
                    if (parts.length > 1) limit = Integer.parseInt(parts[1].trim());
                } catch (Exception ignored) {
                    System.out.println("{\"error\":\"bad request\",\"items\":[]}");
                    System.out.flush();
                    continue;
                }
                if (query.trim().isEmpty() || limit <= 0) {
                    System.out.println("{\"items\":[]}");
                } else {
                    System.out.println(searchJson(service, query, Math.min(limit, 50)));
                }
                System.out.flush();
            }
            return;
        }
        if (args.length < 1 || args[0].trim().isEmpty()) {
            System.out.println("{\"items\":[]}");
            return;
        }
        String query = args[0];
        int limit = 20;
        if (args.length > 1) {
            try { limit = Integer.parseInt(args[1]); } catch (Exception ignored) {}
        }
        System.out.println(searchJson(service, query, Math.min(limit, 50)));
    }
}
