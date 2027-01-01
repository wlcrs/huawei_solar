"""Registers which are not (yet) defined by the huawei-solar library."""

from huawei_solar import RegisterName
from huawei_solar.register_definitions import I16Register
from huawei_solar.registers import REGISTERS

PHASE_A_ACTIVE_POWER_PERCENTAGE = RegisterName("phase_a_active_power_percentage")
PHASE_B_ACTIVE_POWER_PERCENTAGE = RegisterName("phase_b_active_power_percentage")
PHASE_C_ACTIVE_POWER_PERCENTAGE = RegisterName("phase_c_active_power_percentage")

# The inverter also accepts writes to these registers. They are deliberately not
# marked as writeable: the integration must only read them.
for _name, _address in (
    (PHASE_A_ACTIVE_POWER_PERCENTAGE, 45235),
    (PHASE_B_ACTIVE_POWER_PERCENTAGE, 45236),
    (PHASE_C_ACTIVE_POWER_PERCENTAGE, 45237),
):
    # setdefault: a definition in the library takes precedence
    REGISTERS.setdefault(_name, I16Register("%", 100, _address))
