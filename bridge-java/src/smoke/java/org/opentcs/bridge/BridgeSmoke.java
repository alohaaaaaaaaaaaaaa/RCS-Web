// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.inject.Guice;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.ServiceLoader;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;
import org.opentcs.customizations.kernel.KernelExecutor;
import org.opentcs.customizations.kernel.KernelInjectionModule;
import org.opentcs.data.model.Point;
import org.opentcs.data.model.Vehicle;
import org.opentcs.data.order.DriveOrder;
import org.opentcs.data.order.Route;
import org.opentcs.data.order.TransportOrder;
import org.opentcs.drivers.vehicle.MovementCommand;

/** Offline integration check against an ephemeral loopback simulator. */
public final class BridgeSmoke {
  private BridgeSmoke() {
  }

  private static void check(boolean condition, String message) {
    if (!condition) {
      throw new AssertionError(message);
    }
  }

  private static void await(BooleanSupplier condition, String message) throws InterruptedException {
    for (int n = 0; n < 100; n++) {
      if (condition.getAsBoolean()) {
        return;
      }
      Thread.sleep(50);
    }
    throw new AssertionError(message);
  }

  public static void main(String[] args) throws Exception {
    String token = "simulation-test-token-for-local-use";
    HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
    String url = "http://127.0.0.1:" + server.getAddress().getPort();
    Map<String, String> config = Map.of("BRIDGE_SIM_URL", url, "BRIDGE_TOKEN", token);
    Vehicle vehicle = new Vehicle("V 1").withProperties(Map.of(
        "bridge:simulation", "true", "bridge:initialPosition", "A",
        "bridge:url", "http://invalid.example", "bridge:token", "ignored"));
    check(!BridgeCommAdapter.isConfigured(new Vehicle("V2"), config), "opt-in required");
    check(!BridgeCommAdapter.isConfigured(vehicle, Map.of("BRIDGE_SIM_URL", url)), "token required");
    check(!BridgeCommAdapter.isConfigured(vehicle, Map.of("BRIDGE_SIM_URL", "http://example.org",
        "BRIDGE_TOKEN", token)), "nonlocal plaintext address must be rejected");
    check(new BridgeCommunicationAdapterDescription().isSimVehicleCommAdapter(), "simulation only");

    AtomicBoolean healthy = new AtomicBoolean(true);
    AtomicInteger pulls = new AtomicInteger();
    AtomicReference<String> ack = new AtomicReference<>();
    AtomicInteger executed = new AtomicInteger();
    AtomicBoolean moved = new AtomicBoolean();
    ObjectMapper json = new ObjectMapper();
    server.createContext("/bridge/v1/vehicles/V 1/", exchange -> {
      try (exchange) {
        if (!healthy.get() || !token.equals(exchange.getRequestHeaders().getFirst("X-Bridge-Token"))) {
          exchange.sendResponseHeaders(401, -1);
          return;
        }
        String body;
        if (exchange.getRequestMethod().equals("GET")
            && exchange.getRequestURI().getPath().endsWith("/pull")) {
          pulls.incrementAndGet();
          String id = ack.getAndSet(null);
          body = "{\"positionName\":" + (moved.get() ? "\"B\"" : "null")
              + ",\"state\":\"IDLE\",\"completedCommandIds\":"
              + (id == null ? "[]" : "[\"" + id + "\"]") + "}";
        }
        else if (exchange.getRequestMethod().equals("POST")
            && exchange.getRequestURI().getPath().endsWith("/commands")) {
          var request = json.readTree(exchange.getRequestBody());
          if (!"B".equals(request.get("destinationPoint").textValue())
              || !"V 1".equals(request.get("vehicle").textValue())) {
            exchange.sendResponseHeaders(422, -1);
            return;
          }
          moved.set(true);
          ack.set(request.get("commandId").textValue());
          body = "{\"ok\":true}";
        }
        else {
          exchange.sendResponseHeaders(404, -1);
          return;
        }
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        exchange.sendResponseHeaders(200, bytes.length);
        exchange.getResponseBody().write(bytes);
      }
    });
    server.start();
    var kernel = Executors.newSingleThreadScheduledExecutor();
    var adapter = new BridgeCommAdapter(vehicle, kernel, config);
    try {
      var module = ServiceLoader.load(KernelInjectionModule.class).stream()
          .filter(p -> p.type() == BridgeCommAdapterModule.class).findFirst().orElseThrow().get();
      var injector = Guice.createInjector(module, binder -> binder.bind(ScheduledExecutorService.class)
          .annotatedWith(KernelExecutor.class).toInstance(kernel));
      check(!injector.getInstance(BridgeCommunicationAdapterFactory.class)
          .providesAdapterFor(new Vehicle("unconfigured")), "factory must default to disabled");
      var from = new Point("A");
      var to = new Point("B");
      var destination = new DriveOrder.Destination(to.getReference()).withOperation("MOVE");
      var drive = new DriveOrder("drive", destination);
      var order = new TransportOrder("order", List.of(drive));
      var unsupported = new TransportOrder("other", List.of(
          new DriveOrder("load", destination.withOperation("LOAD"))));
      var step = new Route.Step(null, from, to, Vehicle.Orientation.FORWARD, 0, 0)
          .withExecutionAllowed(true);
      var cmd = new MovementCommand(order, drive, step, "MOVE", null, true, null, to, "MOVE", Map.of());
      adapter.initialize();
      adapter.getProcessModel().addPropertyChangeListener(event -> {
        if ("COMMAND_EXECUTED".equals(event.getPropertyName())) {
          executed.incrementAndGet();
        }
      });
      check(!adapter.canProcess(order).getValue(), "disabled adapter must reject orders");
      adapter.enable();
      await(adapter::isVehicleConnected, "first authenticated poll should connect");
      check("A".equals(adapter.getProcessModel().getPosition()), "null position lost initial point");
      check(!adapter.canProcess(unsupported).getValue(), "load simulation is unavailable");
      adapter.onVehiclePaused(true);
      check(!adapter.canProcess(order).getValue() && !adapter.enqueueCommand(cmd), "pause ignored");
      adapter.onVehiclePaused(false);
      check(adapter.canProcess(order).getValue() && adapter.enqueueCommand(cmd), "move rejected");
      await(() -> executed.get() == 1, "command acknowledgement missing");
      check(adapter.canAcceptNextCommand() && "B".equals(adapter.getProcessModel().getPosition()),
          "acknowledgement did not release queue or update position");
      healthy.set(false);
      await(() -> !adapter.isVehicleConnected(), "401 must mark simulation offline");
      check(!adapter.enqueueCommand(cmd), "offline adapter accepted command");
      healthy.set(true);
      await(adapter::isVehicleConnected, "reconnection failed");
      adapter.terminate();
      int before = pulls.get();
      Thread.sleep(1200);
      check(!adapter.isVehicleConnected() && before == pulls.get(), "polling leaked after termination");
    }
    finally {
      adapter.terminate();
      kernel.shutdownNow();
      server.stop(0);
    }
  }
}
