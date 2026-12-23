// SPDX-License-Identifier: AGPL-3.0-or-later
package org.rcsweb.dispatch;

import com.google.inject.Guice;
import com.google.inject.Key;
import com.google.inject.TypeLiteral;
import com.google.inject.multibindings.MapBinder;
import com.google.inject.multibindings.Multibinder;
import com.google.inject.util.Modules;
import java.util.Collection;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.ServiceLoader;
import java.util.Set;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import org.opentcs.components.kernel.KernelExtension;
import org.opentcs.components.kernel.services.TCSObjectService;
import org.opentcs.customizations.kernel.ActiveInOperatingMode;
import org.opentcs.customizations.kernel.KernelInjectionModule;
import org.opentcs.data.model.Path;
import org.opentcs.data.model.Point;
import org.opentcs.data.model.Pose;
import org.opentcs.data.model.Triple;
import org.opentcs.data.model.Vehicle;
import org.opentcs.data.order.DriveOrder;
import org.opentcs.data.order.Route;
import org.opentcs.data.order.TransportOrder;
import org.opentcs.strategies.basic.dispatching.AssignmentCandidate;
import org.opentcs.strategies.basic.dispatching.selection.AssignmentCandidateSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.ParkVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.RechargeVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.ReparkVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.VehicleSelectionFilter;

/** Standalone regression tests using the same openTCS classes as the deployed dispatcher. */
public final class FilterTest {
  private static final Point A = new Point("A").withPose(pose(-500, 250));
  private static final Point B = new Point("B").withPose(pose(2000, 1250));
  private static final Vehicle IDLE = new Vehicle("V1")
      .withIntegrationLevel(Vehicle.IntegrationLevel.TO_BE_UTILIZED)
      .withState(Vehicle.State.IDLE)
      .withCurrentPosition(A.getReference());

  public static void main(String[] args) {
    bindings();
    operatingSessions();
    vehicleState();
    telemetry();
    routeCost();
    System.out.println("RCS admission filters passed");
  }

  private static void bindings() {
    // RunKernel combines default and extension bindings via Modules.override.
    var module = ServiceLoader.load(KernelInjectionModule.class).stream()
        .filter(provider -> provider.type() == AdmissionModule.class)
        .findFirst().orElseThrow().get();
    AssignmentCandidateSelectionFilter existing = candidate -> List.of("built-in");
    var injector = Guice.createInjector(Modules.override(binder -> {
      Multibinder.newSetBinder(binder, AssignmentCandidateSelectionFilter.class)
          .addBinding().toInstance(existing);
      MapBinder.newMapBinder(binder, TypeLiteral.get(String.class),
          new TypeLiteral<Comparator<AssignmentCandidate>>() {})
          .addBinding("BY_AGE").toInstance((left, right) -> 0);
      binder.bind(TCSObjectService.class).toProvider(() -> {
        throw new AssertionError("Plant requested before operating mode");
      });
    }).with(module));
    var extensions = injector.getInstance(Key.get(
        new TypeLiteral<Set<KernelExtension>>() {}, ActiveInOperatingMode.class));
    var filter = injector.getInstance(AdmissionFilter.class);
    check(extensions.contains(injector.getInstance(AdmissionServer.class)), "server singleton");
    check(extensions.contains(filter), "filter singleton");
    check(injector.getInstance(Key.get(new TypeLiteral<Set<VehicleSelectionFilter>>() {}))
        .contains(filter), "vehicle selection");
    check(injector.getInstance(Key.get(new TypeLiteral<Set<ParkVehicleSelectionFilter>>() {}))
        .contains(filter), "parking");
    check(injector.getInstance(Key.get(new TypeLiteral<Set<ReparkVehicleSelectionFilter>>() {}))
        .contains(filter), "reparking");
    check(injector.getInstance(Key.get(new TypeLiteral<Set<RechargeVehicleSelectionFilter>>() {}))
        .contains(filter), "recharging");
    var candidates = injector.getInstance(Key.get(
        new TypeLiteral<Set<AssignmentCandidateSelectionFilter>>() {}));
    check(candidates.size() == 2 && candidates.contains(existing), "preserve built-in filters");
    var priorities = injector.getInstance(Key.get(
        new TypeLiteral<Map<String, Comparator<AssignmentCandidate>>>() {}));
    check(priorities.containsKey("BY_AGE")
        && priorities.get("RCS_ROUTE_COST") == injector.getInstance(RouteCost.class),
        "register a shared comparator alongside the built-in priorities");
    var vehicles = injector.getInstance(Key.get(new TypeLiteral<Map<String, Comparator<Vehicle>>>() {}));
    var vehicleTier = vehicles.get("RCS_IDLE_FIRST");
    var candidateTier = priorities.get("RCS_IDLE_FIRST");
    var tiers = List.of(IDLE, IDLE.withState(Vehicle.State.CHARGING),
        IDLE.withState(Vehicle.State.EXECUTING));
    for (int i = 0; i < tiers.size(); i++) {
      for (int j = 0; j < tiers.size(); j++) {
        var left = tiers.get(i);
        var right = tiers.get(j);
        check(vehicleTier.compare(left, right) == Integer.compare(i, j), "vehicle tier order");
        check(candidateTier.compare(trip(left, leg(null, 10)), trip(right, leg(null, 0)))
            == Integer.compare(i, j), "candidate tier before route cost");
      }
    }
  }

  private static void operatingSessions() {
    AtomicInteger reads = new AtomicInteger();
    var filter = new AdmissionFilter(
        () -> reads.incrementAndGet() == 1 ? Set.of(A, B) : Set.of(B), key -> true);
    expect(filter.apply(IDLE), "rcs:plant-not-ready");
    filter.initialize();
    filter.initialize();
    expect(filter.apply(IDLE)); // no precise position is normal for loopback
    expect(filter.apply(IDLE.withCurrentPosition(null)), "rcs:unknown-position");
    expect(filter.apply(IDLE.withPose(pose(-1500, 2250))));
    expect(filter.apply(IDLE.withPose(pose(3000, -750))));
    expect(filter.apply(IDLE.withPose(pose(-1501, 250))), "rcs:position-outside-map");
    expect(filter.apply(IDLE.withPose(pose(0, 2251))), "rcs:position-outside-map");
    check(reads.get() == 1, "fetch points once per operating session");
    filter.terminate();
    expect(filter.apply(IDLE), "rcs:plant-not-ready");
    filter.initialize();
    expect(filter.apply(IDLE), "rcs:unknown-position");
    expect(filter.apply(IDLE.withCurrentPosition(B.getReference()).withPose(A.getPose())),
        "rcs:position-outside-map");
  }

  private static void vehicleState() {
    var filter = new AdmissionFilter(() -> Set.of(A), key -> true);
    filter.initialize();
    expect(filter.apply(IDLE.withPaused(true)), "rcs:paused");
    expect(filter.apply(IDLE.withProperty("vda5050:paused", "TRUE")), "rcs:paused");
    expect(filter.apply(IDLE.withProperty("vda5050:paused", "false")));
    expect(filter.apply(IDLE.withIntegrationLevel(Vehicle.IntegrationLevel.TO_BE_RESPECTED)),
        "rcs:not-in-service");
    for (var state : List.of(Vehicle.State.ERROR, Vehicle.State.UNAVAILABLE, Vehicle.State.UNKNOWN)) {
      expect(filter.apply(IDLE.withState(state)), "rcs:unavailable");
    }
    // The built-in dispatcher evaluates energy thresholds and dispensable orders.
    expect(filter.apply(IDLE.withState(Vehicle.State.CHARGING)));
    expect(filter.apply(IDLE.withState(Vehicle.State.EXECUTING)));
  }

  private static void telemetry() {
    var permit = new AtomicReference<>("uagv/v2/acme/42");
    var filter = new AdmissionFilter(() -> Set.of(A), registration ->
        permit.get() != null && (registration == null || registration.key().equals(permit.get())));
    filter.initialize();
    Vehicle vda = IDLE.withProperty("vda5050:manufacturer", "acme")
        .withProperty("vda5050:serialNumber", "42");
    var mapped = new AdmissionFilter(() -> Set.of(A, B.withProperty("vda5050:mapId", "point")),
        registration -> registration.mapId().equals(
            registration.node().equals("A") ? "default" : "point"));
    mapped.initialize();
    expect(mapped.apply(vda), "rcs:admission-unconfirmed");
    Vehicle atA = vda.withProperty("vda5050:mapId", "default");
    expect(mapped.apply(atA));
    expect(mapped.apply(atA.withCurrentPosition(B.getReference())));
    expect(filter.apply(vda));
    expect(filter.apply(vda.withProperty("vda5050:version", "2.0.0")));
    expect(filter.apply(vda.withProperty("vda5050:serialNumber", "43")), "rcs:admission-unconfirmed");
    expect(filter.apply(IDLE.withProperty("vda5050:serialNumber", "42")), "rcs:invalid-vda-identity");
    expect(filter.apply(IDLE.withProperty(Vehicle.PREFERRED_ADAPTER,
        "org.opentcs.commadapter.vehicle.vda5050.CommAdapterFactoryImpl")), "rcs:invalid-vda-identity");
    expect(filter.apply(vda.withProperty("vda5050:version", "bad")), "rcs:invalid-vda-identity");
    for (String invalid : List.of("", " ", "a/b", "+", "#")) {
      expect(filter.apply(vda.withProperty("vda5050:manufacturer", invalid)), "rcs:invalid-vda-identity");
    }
    permit.set("robots/v1/acme/42");
    Vehicle v1 = vda.withProperty("vda5050:interfaceName", "robots")
        .withProperty("vda5050:version", "1.1");
    expect(filter.apply(v1));
    var candidateFilter = new AdmissionModule.CandidateFilter(filter, new RouteCost(() -> Set.of()));
    var route = new Route(List.of(new Route.Step(null, null, A, Vehicle.Orientation.FORWARD, 0, 0)));
    var drives = List.of(new DriveOrder("d", new DriveOrder.Destination(A.getReference())).withRoute(route));
    var order = new TransportOrder("order", drives).withIntendedVehicle(v1.getReference());
    var candidate = new AssignmentCandidate(v1, order, drives);
    expect(candidateFilter.apply(candidate));
    permit.set(null);
    expect(candidateFilter.apply(candidate), "rcs:admission-unconfirmed");
    expect(filter.apply(IDLE), "rcs:admission-unconfirmed");
  }

  private static void routeCost() {
    var ab = new Path("AB", A.getReference(), B.getReference());
    var ba = new Path("BA", B.getReference(), A.getReference());
    var clear = new Path("clear", A.getReference(), B.getReference());
    var self = IDLE.withState(Vehicle.State.CHARGING)
        .withAllocatedResources(List.of(Set.of(ab.getReference(), clear.getReference())));
    var mover = new Vehicle("V2").withState(Vehicle.State.EXECUTING)
        .withClaimedResources(List.of(Set.of(ab.getReference(), A.getReference())));
    var processor = new Vehicle("V3").withProcState(Vehicle.ProcState.PROCESSING_ORDER)
        .withAllocatedResources(List.of(Set.of(B.getReference()), Set.of(ba.getReference())));
    var inactive = new Vehicle("V4").withState(Vehicle.State.IDLE)
        .withClaimedResources(List.of(Set.of(clear.getReference())));
    var fleet = new AtomicReference<>(Set.of(self, mover, processor, inactive));
    var reads = new AtomicInteger();
    var cost = new RouteCost(() -> {
      reads.incrementAndGet();
      return fleet.get();
    });
    var admission = new AdmissionFilter(() -> Set.of(A, B), key -> true);
    admission.initialize();
    var filter = new AdmissionModule.CandidateFilter(admission, cost);
    var shortTrip = trip(self, leg(ab, 1));
    var freeTrip = trip(self, leg(clear, 2));
    expect(filter.apply(shortTrip));
    expect(filter.apply(freeTrip));
    check(reads.get() == 0, "no fleet reads before comparison");
    check(cost.compare(shortTrip, freeTrip) > 0, "another owner outweighs a shorter trip");
    fleet.set(Set.of());
    check(cost.compare(trip(self, leg(null, 0)), freeTrip) < 0, "already at the destination");
    check(cost.compare(trip(self, leg(ab, 2), leg(ba, 3), leg(ab, 4)),
        trip(self, leg(clear, 1_000_009))) == 0, "sum all legs and penalize each path once");
    check(cost.compare(trip(self, leg(clear, 5)), trip(self, leg(null, 5))) == 0,
        "ignore own and inactive claims, leave ties to next priority");
    check(cost.compare(trip(mover, leg(clear, 1)), trip(mover, leg(null, 500_001))) == 0,
        "charging vehicle's resources count for others");
    check(cost.compare(trip(self, leg(ab, Long.MAX_VALUE - 1)), freeTrip) > 0,
        "penalty cannot wrap");
    check(cost.compare(trip(self, leg(clear, Long.MAX_VALUE), leg(ba, 1)), freeTrip) > 0,
        "overflowed multi-leg route cannot sort ahead of valid routes");
    check(cost.compare(freeTrip, shortTrip) < 0 && reads.get() == 1,
        "one stable fleet snapshot per sort");
    expect(filter.apply(shortTrip));
    check(cost.compare(shortTrip, freeTrip) < 0 && reads.get() == 2,
        "next selection sees newly free paths");
  }

  private static DriveOrder leg(Path path, long cost) {
    Point target = path == null || path.getDestinationPoint().equals(A.getReference()) ? A : B;
    Point from = path == null ? null : target == B ? A : B;
    var step = new Route.Step(path, from, target, Vehicle.Orientation.FORWARD, 0, cost);
    return new DriveOrder("leg", new DriveOrder.Destination(target.getReference()))
        .withRoute(new Route(List.of(step)));
  }

  private static AssignmentCandidate trip(Vehicle vehicle, DriveOrder... legs) {
    var drives = List.of(legs);
    return new AssignmentCandidate(vehicle, new TransportOrder("trip", drives), drives);
  }

  private static Pose pose(long x, long y) {
    return new Pose(new Triple(x, y, 0), Double.NaN);
  }

  private static void expect(Collection<String> result, String... expected) {
    check(result.equals(List.of(expected)), "Expected " + List.of(expected) + ", got " + result);
  }

  private static void check(boolean success, String message) {
    if (!success) throw new AssertionError(message);
  }
}
