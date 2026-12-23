// SPDX-License-Identifier: AGPL-3.0-or-later
package org.rcsweb.dispatch;

import com.fasterxml.jackson.core.JsonParser;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.opentcs.components.kernel.KernelExtension;

/**
 * Private site API. The dispatcher only reads an immutable snapshot in memory.
 * Each operating session has a new identity. Neither delayed requests nor a
 * restarted kernel can renew the last session's permits.
 */
public final class AdmissionServer implements KernelExtension {
  static final String PATH = "/v1/admission";
  static final int PROTOCOL = 2;
  static final long HEARTBEAT_MS = 2000;
  static final long MAX_EVIDENCE_MS = 5000;
  private static final int MAX_BYTES = 1024 * 1024;
  private static final ObjectMapper JSON = new ObjectMapper()
      .enable(JsonParser.Feature.STRICT_DUPLICATE_DETECTION)
      .enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
      .enable(DeserializationFeature.FAIL_ON_MISSING_CREATOR_PROPERTIES)
      .disable(DeserializationFeature.ACCEPT_FLOAT_AS_INT);

  record Permit(long sampledUs, long expiresMs, String node, String mapId) {}
  record Update(int protocol, String instance, long issuedUs, Map<String, Permit> permits) {}
  record Status(int protocol, String instance, long startedUs, boolean ready, long issuedUs) {}
  record Registration(String key, String node, String mapId) {}
  record Evidence(long deadline, String node, String mapId) {}
  record Snapshot(long issuedUs, long deadline, Map<String, Evidence> permits) {
    boolean allows(Registration registration, long now) {
      if (now - deadline >= 0) return false;
      if (registration == null) return true;
      Evidence evidence = permits.get(registration.key());
      return evidence != null && now - evidence.deadline() < 0
          && (evidence.node() == null || evidence.node().equals(registration.node()))
          && (evidence.mapId() == null || evidence.mapId().equals(registration.mapId()));
    }
  }

  private final InetSocketAddress address;
  private final byte[] accessKey;
  private volatile Snapshot snapshot;
  private volatile HttpServer server;
  private ExecutorService executor;
  private String instance;
  private long startedUs;

  public AdmissionServer() {
    this(new InetSocketAddress(System.getenv().getOrDefault("RCS_ADMISSION_BIND", "127.0.0.1"),
             Integer.parseInt(System.getenv().getOrDefault("RCS_ADMISSION_PORT", "55201"))),
         System.getenv().getOrDefault("KERNEL_API_KEY", ""));
  }

  AdmissionServer(InetSocketAddress address, String key) {
    if (key.isBlank() && !address.getAddress().isLoopbackAddress()) {
      throw new IllegalArgumentException("KERNEL_API_KEY required outside loopback");
    }
    this.address = address;
    accessKey = key.getBytes(StandardCharsets.UTF_8);
  }

  @Override
  public synchronized void initialize() {
    if (server != null) return;
    startedUs = ChronoUnit.MICROS.between(Instant.EPOCH, Instant.now());
    instance = UUID.randomUUID().toString();
    snapshot = null;
    try {
      HttpServer http = HttpServer.create(address, 32);
      http.createContext(PATH, this::handle);
      executor = Executors.newFixedThreadPool(2, Thread.ofPlatform().daemon()
          .name("rcs-admission-", 0).factory());
      http.setExecutor(executor);
      http.start();
      server = http;
    } catch (IOException e) {
      throw new IllegalStateException("Cannot start RCS admission service", e);
    }
  }

  @Override
  public boolean isInitialized() {
    return server != null;
  }

  @Override
  public synchronized void terminate() {
    if (server == null) return;
    snapshot = null;
    instance = null;
    server.stop(0);
    server = null;
    executor.shutdownNow();
  }

  int port() {
    return server.getAddress().getPort();
  }

  boolean allowed(Registration registration) {
    Snapshot current = snapshot;
    return current != null && current.allows(registration, System.nanoTime());
  }

  // Only this section runs under the lifecycle lock. Never read from the wire
  // or wait for a publisher while holding a lock needed by the kernel.
  private synchronized Status status(Update incoming) {
    if (instance == null) return null;
    if (incoming != null) {
      if (incoming.protocol() != PROTOCOL || !instance.equals(incoming.instance())
          || (snapshot != null && incoming.issuedUs() <= snapshot.issuedUs())) {
        return null;
      }
      Snapshot next = validate(incoming, startedUs, System.currentTimeMillis(), System.nanoTime());
      if (next == null) return null;
      snapshot = next;
    }
    return new Status(PROTOCOL, instance, startedUs, allowed(null),
        snapshot == null ? 0 : snapshot.issuedUs());
  }

  // Convert the original deadlines (including time already spent in transit)
  // to a monotonic clock exactly once, so a wall-clock adjustment cannot extend them.
  static Snapshot validate(Update update, long startedUs, long nowMs, long ticks) {
    long stamp = update.issuedUs() / 1000;
    if (stamp < nowMs - 1000 || stamp > nowMs + 250 || update.permits() == null) {
      return null;
    }
    Map<String, Evidence> permits = new HashMap<>();
    for (var entry : update.permits().entrySet()) {
      String key = entry.getKey();
      Permit permit = entry.getValue();
      if (key.isBlank() || permit == null || permit.expiresMs() > stamp + MAX_EVIDENCE_MS
          || (permit.node() == null && permit.mapId() == null)) return null;
      // A heartbeat from the new session must not reauthorize an old observation.
      if (permit.sampledUs() <= startedUs || permit.sampledUs() > update.issuedUs() + 250_000) {
        continue;
      }
      long end = Math.min(permit.expiresMs(), permit.sampledUs() / 1000 + MAX_EVIDENCE_MS);
      if (end > nowMs) {
        permits.put(key, new Evidence(ticks + TimeUnit.MILLISECONDS.toNanos(end - nowMs),
            permit.node(), permit.mapId()));
      }
    }
    return new Snapshot(update.issuedUs(),
        ticks + TimeUnit.MILLISECONDS.toNanos(stamp + HEARTBEAT_MS - nowMs), Map.copyOf(permits));
  }

  private void handle(HttpExchange request) throws IOException {
    try (request) {
      if (!PATH.equals(request.getRequestURI().getRawPath())) {
        request.sendResponseHeaders(404, -1);
        return;
      }
      String provided = request.getRequestHeaders().getFirst("X-Api-Access-Key");
      if (accessKey.length > 0 && (provided == null
          || !MessageDigest.isEqual(accessKey, provided.getBytes(StandardCharsets.UTF_8)))) {
        request.sendResponseHeaders(403, -1);
        return;
      }
      Update update = null;
      if ("PUT".equals(request.getRequestMethod())) {
        byte[] data = request.getRequestBody().readNBytes(MAX_BYTES + 1);
        if (data.length > MAX_BYTES) {
          request.sendResponseHeaders(413, -1);
          return;
        }
        try {
          update = JSON.readValue(data, Update.class);
        } catch (IOException malformed) {
          request.sendResponseHeaders(400, -1);
          return;
        }
        if (update == null) {
          request.sendResponseHeaders(400, -1);
          return;
        }
      } else if (!"GET".equals(request.getRequestMethod())) {
        request.sendResponseHeaders(405, -1);
        return;
      }
      Status result = status(update);
      if (result == null) {
        request.sendResponseHeaders(409, -1);
        return;
      }
      byte[] body = JSON.writeValueAsBytes(result);
      request.getResponseHeaders().set("Content-Type", "application/json");
      request.getResponseHeaders().set("Cache-Control", "no-store");
      request.sendResponseHeaders(200, body.length);
      request.getResponseBody().write(body);
    }
  }
}
