package dev.opspilot.orders.contract;

import static java.nio.charset.StandardCharsets.UTF_8;

import com.jayway.jsonpath.JsonPath;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Stands in for the payments service. POST /charges takes and answers the same JSON as the
 * FastAPI service (opsdemo/payments/app.py): a body without snake_case order_id and amount_cents
 * gets a 422, and a charge comes back with fields the orders client does not map.
 */
final class PaymentsStub {

    record Received(String body, Map<String, String> headers) {

        String header(String name) {
            return headers.get(name);
        }
    }

    private final HttpServer server;
    private final List<Received> received = new CopyOnWriteArrayList<>();
    private final AtomicInteger charges = new AtomicInteger();
    private volatile int status = 201;
    private volatile long delayMs;

    private PaymentsStub(HttpServer server) {
        this.server = server;
    }

    static PaymentsStub start() {
        try {
            HttpServer server = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
            PaymentsStub stub = new PaymentsStub(server);
            server.createContext("/charges", stub::charge);
            server.setExecutor(Executors.newCachedThreadPool(runnable -> {
                Thread thread = new Thread(runnable, "payments-stub");
                thread.setDaemon(true);
                return thread;
            }));
            server.start();
            return stub;
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }

    String baseUrl() {
        return "http://127.0.0.1:" + server.getAddress().getPort();
    }

    void reset() {
        status = 201;
        delayMs = 0;
        received.clear();
    }

    void failWith(int status) {
        this.status = status;
    }

    void delay(long millis) {
        delayMs = millis;
    }

    List<Received> received() {
        return List.copyOf(received);
    }

    private void charge(HttpExchange exchange) throws IOException {
        String body = new String(exchange.getRequestBody().readAllBytes(), UTF_8);
        Map<String, String> headers = new TreeMap<>(String.CASE_INSENSITIVE_ORDER);
        exchange.getRequestHeaders().forEach((name, values) -> headers.put(name, String.join(",", values)));
        received.add(new Received(body, headers));
        if (delayMs > 0) {
            try {
                Thread.sleep(delayMs);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
        }
        int answer = status;
        String response;
        Object orderId = read(body, "$.order_id");
        Object amount = read(body, "$.amount_cents");
        if (!(orderId instanceof Number) || !(amount instanceof Number)) {
            answer = 422;
            response = "{\"detail\":[{\"type\":\"missing\",\"msg\":\"Field required\"}]}";
        } else if (answer == 201) {
            response = "{\"charge_id\":\"ch_%016x\",\"order_id\":%s,\"status\":\"captured\",\"amount_cents\":%s,\"currency\":\"USD\"}"
                    .formatted(charges.incrementAndGet(), orderId, amount);
        } else {
            response = "{\"error\":\"internal_error\",\"detail\":\"unexpected error\"}";
        }
        byte[] bytes = response.getBytes(UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json");
        exchange.sendResponseHeaders(answer, bytes.length);
        exchange.getResponseBody().write(bytes);
        exchange.close();
    }

    private static Object read(String json, String path) {
        try {
            return JsonPath.read(json, path);
        } catch (RuntimeException e) {
            return null;
        }
    }
}
