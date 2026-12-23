// SPDX-License-Identifier: AGPL-3.0-or-later
package org.rcsweb.dispatch;

import jakarta.inject.Inject;
import jakarta.inject.Provider;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HashSet;
import java.util.IdentityHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Supplier;
import org.opentcs.components.kernel.services.TCSObjectService;
import org.opentcs.data.model.Path;
import org.opentcs.data.model.Vehicle;
import org.opentcs.strategies.basic.dispatching.AssignmentCandidate;

/** Rank the routes computed by openTCS, leaving resource allocation to its scheduler. */
final class RouteCost implements Comparator<AssignmentCandidate> {
  private static final long CONTENTION_PER_PATH = 500_000;
  private final Supplier<Set<Vehicle>> fleet;
  private final Map<AssignmentCandidate, Long> scores = new IdentityHashMap<>();
  private Map<String, Set<String>> owners;

  @Inject
  RouteCost(Provider<TCSObjectService> objects) {
    this(() -> objects.get().fetch(Vehicle.class));
  }

  RouteCost(Supplier<Set<Vehicle>> fleet) {
    this.fleet = fleet;
  }

  // In openTCS 7.5 OrderAssigner filters the entire candidate set, then sorts it
  // on the kernel thread. Freeze one occupancy snapshot for that sort, including
  // candidates compared late. Single-candidate assignments need no fleet read.
  void resetBeforeSort() {
    if (owners != null) {
      owners = null;
      scores.clear();
    }
  }

  @Override
  public int compare(AssignmentCandidate left, AssignmentCandidate right) {
    if (owners == null) {
      owners = pathOwners(fleet.get());
    }
    return Long.compare(scores.computeIfAbsent(left, this::score),
                        scores.computeIfAbsent(right, this::score));
  }

  private static Map<String, Set<String>> pathOwners(Set<Vehicle> vehicles) {
    Map<String, Set<String>> result = new HashMap<>();
    for (Vehicle vehicle : vehicles) {
      if (!vehicle.hasProcState(Vehicle.ProcState.PROCESSING_ORDER)
          && !vehicle.hasState(Vehicle.State.EXECUTING)
          && !vehicle.hasState(Vehicle.State.CHARGING)) {
        continue;
      }
      for (var groups : List.of(vehicle.getClaimedResources(), vehicle.getAllocatedResources())) {
        for (var group : groups) {
          for (var resource : group) {
            if (resource.getReferentClass() == Path.class) {
              result.computeIfAbsent(resource.getName(), ignored -> new HashSet<>())
                  .add(vehicle.getName());
            }
          }
        }
      }
    }
    return result;
  }

  private long score(AssignmentCandidate candidate) {
    long cost = candidate.getCompleteRoutingCosts();
    if (cost < 0) return Long.MAX_VALUE; // Overflow in a sum of non-negative route costs.
    if (owners.isEmpty()) return cost;
    String vehicle = candidate.getVehicle().getName();
    Set<String> conflicts = new HashSet<>();
    for (var drive : candidate.getDriveOrders()) {
      for (var step : drive.getRoute().getSteps()) {
        Path path = step.getPath();
        if (path == null) continue; // Already at this destination.
        Set<String> users = owners.get(path.getName());
        if (users != null && (users.size() > 1 || !users.contains(vehicle))) {
          conflicts.add(path.getName());
        }
      }
    }
    long penalty = CONTENTION_PER_PATH * conflicts.size();
    return cost > Long.MAX_VALUE - penalty ? Long.MAX_VALUE : cost + penalty;
  }
}
