package dev.opspilot.orders.contract;

import static org.awaitility.Awaitility.await;

import com.jayway.jsonpath.JsonPath;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Predicate;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.springframework.boot.test.system.CapturedOutput;

/**
 * Talks to the running service over HTTP/1.1 the way its real clients do (storefront and the
 * control plane with httpx, Prometheus, the MCP server), and reads its JSON log lines.
 */
final class ServiceClient {

    record Reply(int status, String contentType, String body) {

        <T> T json(String path) {
            return JsonPath.read(body, path);
        }
    }

    record Sample(String name, Map<String, String> labels, double value) {}

    private static final HttpClient HTTP = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1)
            .connectTimeout(Duration.ofSeconds(5))
            .build();
    private static final Pattern SAMPLE = Pattern.compile("^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\\{(.*)})? (\\S+)");
    private static final Pattern LABEL = Pattern.compile("([a-zA-Z_][a-zA-Z0-9_]*)=\"((?:[^\"\\\\]|\\\\.)*)\"");

    private final String base;

    ServiceClient(int port) {
        this.base = "http://127.0.0.1:" + port;
    }

    Reply get(String path, String... headers) {
        return send("GET", path, null, headers);
    }

    Reply post(String path, String json, String... headers) {
        return send("POST", path, json, headers);
    }

    Reply put(String path, String json) {
        return send("PUT", path, json);
    }

    Reply delete(String path) {
        return send("DELETE", path, null);
    }

    Reply send(String method, String path, String body, String... headers) {
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(base + path)).timeout(Duration.ofSeconds(30));
        if (body != null) {
            request.header("Content-Type", "application/json");
        }
        for (int i = 0; i < headers.length; i += 2) {
            request.setHeader(headers[i], headers[i + 1]);
        }
        request.method(method, body == null
                ? HttpRequest.BodyPublishers.noBody()
                : HttpRequest.BodyPublishers.ofString(body));
        try {
            HttpResponse<String> response = HTTP.send(request.build(), HttpResponse.BodyHandlers.ofString());
            return new Reply(
                    response.statusCode(), response.headers().firstValue("Content-Type").orElse(null), response.body());
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException(e);
        }
    }

    /** What Prometheus reads from /actuator/prometheus, one sample per line. */
    List<Sample> scrape() {
        Reply reply = get("/actuator/prometheus");
        if (reply.status() != 200) {
            throw new IllegalStateException("scrape failed with HTTP " + reply.status());
        }
        List<Sample> samples = new ArrayList<>();
        for (String line : reply.body().split("\n")) {
            Matcher sample = SAMPLE.matcher(line);
            if (line.startsWith("#") || !sample.find()) {
                continue;
            }
            Map<String, String> labels = new LinkedHashMap<>();
            Matcher label = LABEL.matcher(sample.group(2) == null ? "" : sample.group(2));
            while (label.find()) {
                labels.put(label.group(1), label.group(2));
            }
            samples.add(new Sample(sample.group(1), labels, Double.parseDouble(sample.group(3))));
        }
        return samples;
    }

    /** The JSON log lines written so far, in order. */
    static List<Map<String, Object>> logLines(CapturedOutput output) {
        List<Map<String, Object>> lines = new ArrayList<>();
        for (String line : output.getOut().split("\n")) {
            if (line.startsWith("{")) {
                lines.add(JsonPath.parse(line).json());
            }
        }
        return lines;
    }

    static Map<String, Object> awaitLogLine(CapturedOutput output, Predicate<Map<String, Object>> match) {
        return await().atMost(Duration.ofSeconds(25))
                .until(() -> logLines(output).stream().filter(match).findFirst(), found -> found.isPresent())
                .orElseThrow();
    }

    static Predicate<Map<String, Object>> logger(String name, String messagePrefix) {
        return line -> name.equals(line.get("logger_name"))
                && String.valueOf(line.get("message")).startsWith(messagePrefix);
    }
}
