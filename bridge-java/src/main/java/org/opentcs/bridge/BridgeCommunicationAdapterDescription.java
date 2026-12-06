// SPDX-FileCopyrightText: The OpenTCS Web Authors
// SPDX-License-Identifier: MIT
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
