// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import org.opentcs.drivers.vehicle.VehicleCommAdapterDescription;

/**
 * 桥接适配器描述。
 */
public class BridgeCommunicationAdapterDescription
    extends
      VehicleCommAdapterDescription {

  public BridgeCommunicationAdapterDescription() {
  }

  @Override
  public String getDescription() {
    return "OpenTCS Web Bridge Adapter (HTTP)";
  }

  @Override
  public boolean isSimVehicleCommAdapter() {
    return true;
  }
}
