package dev.opspilot.orders.contract;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;

/** An OTLP/HTTP trace receiver that records what it is sent (the role Jaeger plays in compose). */
final class OtlpStub {

    record Export(String path, String contentType, byte[] body) {}

    private final HttpServer server;
    private final List<Export> exports = new CopyOnWriteArrayList<>();

    private OtlpStub(HttpServer server) {
        this.server = server;
    }

    static OtlpStub start() {
        try {
            HttpServer server = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
            OtlpStub stub = new OtlpStub(server);
            server.createContext("/", stub::receive);
            server.start();
            return stub;
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }

    /** The value docker compose gives OTEL_EXPORTER_OTLP_ENDPOINT: no path, the service adds it. */
    String baseUrl() {
        return "http://127.0.0.1:" + server.getAddress().getPort();
    }

    List<Export> exports() {
        return List.copyOf(exports);
    }

    private void receive(HttpExchange exchange) throws IOException {
        byte[] body = exchange.getRequestBody().readAllBytes();
        exports.add(new Export(
                exchange.getRequestURI().getPath(), exchange.getRequestHeaders().getFirst("Content-Type"), body));
        exchange.getResponseHeaders().set("Content-Type", "application/x-protobuf");
        exchange.sendResponseHeaders(200, -1);
        exchange.close();
    }
}
