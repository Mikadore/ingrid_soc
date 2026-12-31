# Buildroot external tree makefile for Ingrid SoC RV64IMAC Linux bring-up.
include $(sort $(wildcard $(BR2_EXTERNAL_INGRID_RV64_PATH)/package/*/*.mk))
