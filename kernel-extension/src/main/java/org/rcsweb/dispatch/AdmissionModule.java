// SPDX-License-Identifier: AGPL-3.0-or-later
package org.rcsweb.dispatch;

import static com.google.inject.multibindings.Multibinder.newSetBinder;

import com.google.inject.TypeLiteral;
import com.google.inject.multibindings.MapBinder;
import jakarta.inject.Inject;
import jakarta.inject.Singleton;
import java.util.Collection;
import java.util.Comparator;
import org.opentcs.customizations.kernel.KernelInjectionModule;
import org.opentcs.data.model.Vehicle;
import org.opentcs.strategies.basic.dispatching.AssignmentCandidate;
import org.opentcs.strategies.basic.dispatching.selection.AssignmentCandidateSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.ParkVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.RechargeVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.ReparkVehicleSelectionFilter;
import org.opentcs.strategies.basic.dispatching.selection.VehicleSelectionFilter;

/** Add admission checks to the standard openTCS dispatcher and its existing filters. */
public final class AdmissionModule extends KernelInjectionModule {
  @Override
  protected void configure() {
    // Scope the concrete bindings so all hooks see the same operating-mode instances.
    bind(AdmissionServer.class).in(Singleton.class);
    bind(AdmissionFilter.class).in(Singleton.class);
    bind(RouteCost.class).in(Singleton.class);
    extensionsBinderOperating().addBinding().to(AdmissionServer.class);
    extensionsBinderOperating().addBinding().to(AdmissionFilter.class);

    // Reject early, before routing or creating a parking/recharging order.
    newSetBinder(binder(), VehicleSelectionFilter.class).addBinding().to(AdmissionFilter.class);
    newSetBinder(binder(), ParkVehicleSelectionFilter.class).addBinding().to(AdmissionFilter.class);
    newSetBinder(binder(), ReparkVehicleSelectionFilter.class).addBinding().to(AdmissionFilter.class);
    newSetBinder(binder(), RechargeVehicleSelectionFilter.class).addBinding().to(AdmissionFilter.class);
    newSetBinder(binder(), AssignmentCandidateSelectionFilter.class).addBinding().to(CandidateFilter.class);

    // Both assignment directions need consistent ordering between charging
    // vehicles and those executing a dispensable order.
    Comparator<Vehicle> idleFirst = Comparator.comparingInt(vehicle -> switch (vehicle.getState()) {
      case IDLE -> 0;
      case CHARGING -> 1;
      default -> 2;
    });
    MapBinder.newMapBinder(binder(), TypeLiteral.get(String.class),
        new TypeLiteral<Comparator<Vehicle>>() {})
        .addBinding("RCS_IDLE_FIRST").toInstance(idleFirst);
    var priorities = MapBinder.newMapBinder(binder(), TypeLiteral.get(String.class),
        new TypeLiteral<Comparator<AssignmentCandidate>>() {});
    priorities.addBinding("RCS_IDLE_FIRST")
        .toInstance(Comparator.comparing(AssignmentCandidate::getVehicle, idleFirst));
    priorities.addBinding("RCS_ROUTE_COST").to(RouteCost.class);
  }

  // Reserved orders, sequence successors and immediate assignments can skip vehicle selection.
  static final class CandidateFilter implements AssignmentCandidateSelectionFilter {
    private final AdmissionFilter admission;
    private final RouteCost routeCost;

    @Inject
    CandidateFilter(AdmissionFilter admission, RouteCost routeCost) {
      this.admission = admission;
      this.routeCost = routeCost;
    }

    @Override
    public Collection<String> apply(AssignmentCandidate candidate) {
      routeCost.resetBeforeSort();
      return admission.apply(candidate.getVehicle());
    }
  }
}
