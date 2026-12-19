set_global_assignment -entity "avmm_bridge_ocm" -library "lib_avmm_bridge_ocm" -name IP_TOOL_NAME "Qsys"
set_global_assignment -entity "avmm_bridge_ocm" -library "lib_avmm_bridge_ocm" -name IP_TOOL_VERSION "25.1"
set_global_assignment -entity "avmm_bridge_ocm" -library "lib_avmm_bridge_ocm" -name IP_TOOL_ENV "Qsys"
set_global_assignment -library "lib_avmm_bridge_ocm" -name SPD_FILE [file join $::quartus(sip_path) "../avmm_bridge_ocm.spd"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "../../avmm_bridge_ocm.qsys"]

set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "avmm_bridge_ocm.v"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/altera_reset_controller.v"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/altera_reset_synchronizer.v"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/altera_reset_controller.sdc"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/avmm_bridge_ocm_mm_interconnect_0.v"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/altera_merlin_slave_translator.sv"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/altera_merlin_master_translator.sv"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/avmm_bridge_ocm_ocm.hex"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/avmm_bridge_ocm_ocm.v"]
set_global_assignment -library "lib_avmm_bridge_ocm" -name MISC_FILE [file join $::quartus(sip_path) "submodules/altera_avalon_mm_bridge.v"]
