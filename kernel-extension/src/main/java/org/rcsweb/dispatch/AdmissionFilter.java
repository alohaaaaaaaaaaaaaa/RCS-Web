// SPDX-License-Identifier: AGPL-3.0-or-later
package org.rcsweb.dispatch;

import jakarta.inject.Inject;
import jakarta.inject.Provider;
import java.util.Collection;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Predicate;
import java.util.function.Supplier;
import java.util.regex.Pattern;
import org.opentcs.components.kernel.KernelExtension;
import org.opentcs.components.kernel.services.TCSObjectService;
import org.opentcs.data.model.Point;
import org.opentcs.data.model.Triple;
import org.opentcs.data.model.Vehicle;
import org.opentcs.strategies.basic.dispatching.selection.ParkVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.RechargeVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.ReparkVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.VehicleSelectionFilter;
import org.rcsweb.dispatch.AdmissionServer.Registration;

/** Local checks only. The kernel thread must never wait for telemetry or an HTTP request. */
final class AdmissionFilter implements KernelExtension, VehicleSelectionFilter,
    ParkVehicleSelectionFilter, ReparkVehicleSelectionFilter, RechargeVehicleSelectionFilter {
  private static final Pattern VERSION = Pattern.compile("[12](?:\\.[0-9]+){0,2}");
  private final Supplier<Set<Point>> points;
  private final Predicate<Registration> allowed;
  private volatile Plant plant;

  @Inject
  AdmissionFilter(Provider<TCSObjectService> objects, AdmissionServer server) {
    this(() -> objects.get().fetch(Point.class), server::allowed);
  }

  AdmissionFilter(Supplier<Set<Point>> points, Predicate<Registration> allowed) {
    this.points = points;
    this.allowed = allowed;
  }

  @Override
  public void initialize() {
    if (!isInitialized()) {
      plant = Plant.from(points.get());
    }
  }

  @Override
  public boolean isInitialized() {
    return plant != null;
  }

  @Override
  public void terminate() {
    plant = null;
  }

  @Override
  public Collection<String> apply(Vehicle vehicle) {
    Plant current = plant;
    if (current == null) {
      return List.of("rcs:plant-not-ready");
    }
    if (vehicle.getIntegrationLevel() != Vehicle.IntegrationLevel.TO_BE_UTILIZED) {
      return List.of("rcs:not-in-service");
    }
    if (vehicle.isPaused() || "true".equalsIgnoreCase(vehicle.getProperty("vda5050:paused"))) {
      return List.of("rcs:paused");
    }
    if (!vehicle.hasState(Vehicle.State.IDLE) && !vehicle.hasState(Vehicle.State.CHARGING)
        && !vehicle.hasState(Vehicle.State.EXECUTING)) {
      return List.of("rcs:unavailable");
    }
    Point point = vehicle.getCurrentPosition() == null ? null
        : current.points().get(vehicle.getCurrentPosition().getName());
    if (point == null) {
      return List.of("rcs:unknown-position");
    }
    Triple position = vehicle.getPose().getPosition();
    if (position != null && !current.contains(position)) {
      return List.of("rcs:position-outside-map");
    }

    var properties = vehicle.getProperties();
    String manufacturer = properties.get("vda5050:manufacturer");
    String serial = properties.get("vda5050:serialNumber");
    Registration registration = null;
    if (manufacturer != null || serial != null || properties.containsKey("vda5050:version")
        || properties.containsKey("vda5050:interfaceName")
        || properties.getOrDefault(Vehicle.PREFERRED_ADAPTER, "").contains(".vda5050.")) {
      // Keep the topic key in sync with fleet.model_state._vda_key. A partially
      // configured VDA vehicle must never take the non-VDA admission path.
      String iface = properties.getOrDefault("vda5050:interfaceName", "uagv");
      String version = properties.getOrDefault("vda5050:version", "2.0");
      if (!validSegment(manufacturer) || !validSegment(serial) || !validSegment(iface)
          || !VERSION.matcher(version).matches()) {
        return List.of("rcs:invalid-vda-identity");
      }
      String key = iface + "/v" + version.charAt(0) + "/" + manufacturer + "/" + serial;
      // Same precedence as the VDA adapter's NodeMapping.toNodePosition().
      String mapId = point.getProperties().getOrDefault("vda5050:mapId",
          properties.getOrDefault("vda5050:mapId", ""));
      registration = new Registration(key, point.getName(), mapId);
    }
    return allowed.test(registration) ? List.of() : List.of("rcs:admission-unconfirmed");
  }

  private static boolean validSegment(String value) {
    return value != null && !value.isBlank() && value.equals(value.strip())
        && value.indexOf('/') < 0 && value.indexOf('+') < 0 && value.indexOf('#') < 0
        && value.indexOf('\0') < 0;
  }

  /** Point coordinates are stable for an operating session. Occupancy changes are irrelevant. */
  private record Plant(Map<String, Point> points, double minX, double maxX, double minY, double maxY) {
    private static final double MARGIN_MM = 1000;

    static Plant from(Set<Point> points) {
      Map<String, Point> byName = new HashMap<>();
      double minX = Double.POSITIVE_INFINITY;
      double maxX = Double.NEGATIVE_INFINITY;
      double minY = Double.POSITIVE_INFINITY;
      double maxY = Double.NEGATIVE_INFINITY;
      for (Point point : points) {
        byName.put(point.getName(), point);
        Triple position = point.getPose().getPosition();
        minX = Math.min(minX, position.getX());
        maxX = Math.max(maxX, position.getX());
        minY = Math.min(minY, position.getY());
        maxY = Math.max(maxY, position.getY());
      }
      return new Plant(Map.copyOf(byName), minX, maxX, minY, maxY);
    }

    boolean contains(Triple position) {
      return position.getX() >= minX - MARGIN_MM && position.getX() <= maxX + MARGIN_MM
          && position.getY() >= minY - MARGIN_MM && position.getY() <= maxY + MARGIN_MM;
    }
  }
}
