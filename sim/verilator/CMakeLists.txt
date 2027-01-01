cmake_minimum_required(VERSION 3.20)
project(ingrid_fabric_sim LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

set(INGRID_VERILOG_FLIST "" CACHE FILEPATH
    "Path to Bender-generated SystemVerilog file list (.f)")
set(INGRID_GENERATED_DIR "" CACHE PATH
    "Path to generated platform C headers (build/generated)")
option(INGRID_SIM_TRACE "Enable Verilator VCD tracing (VM_TRACE)" OFF)
option(INGRID_SIM_COSIM
    "Build the simulator with the opt-in Spike (riscv-isa-sim) tandem lockstep co-simulation addon"
    OFF)
set(INGRID_SPIKE_PREFIX "" CACHE PATH
    "Spike (riscv-isa-sim / libriscv) install prefix; required when INGRID_SIM_COSIM=ON")

if(NOT INGRID_VERILOG_FLIST OR NOT EXISTS "${INGRID_VERILOG_FLIST}")
    message(FATAL_ERROR
        "INGRID_VERILOG_FLIST must point to an existing Bender .f file (got '${INGRID_VERILOG_FLIST}')")
endif()

if(NOT INGRID_GENERATED_DIR OR NOT EXISTS "${INGRID_GENERATED_DIR}")
    message(FATAL_ERROR
        "INGRID_GENERATED_DIR must point to an existing directory (got '${INGRID_GENERATED_DIR}')")
endif()

set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${INGRID_VERILOG_FLIST}")

get_filename_component(INGRID_REPO_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../.." ABSOLUTE)
file(STRINGS "${INGRID_VERILOG_FLIST}" _flist_lines)

set(INGRID_RTL_SOURCES "")
set(INGRID_RTL_INCLUDE_DIRS "")
foreach(_raw_line IN LISTS _flist_lines)
    string(STRIP "${_raw_line}" _line)
    if(_line STREQUAL "" OR _line MATCHES "^#" OR _line MATCHES "^//")
        continue()
    endif()
    if(_line MATCHES "^\\+incdir\\+(.+)$")
        set(_inc "${CMAKE_MATCH_1}")
        if(NOT IS_ABSOLUTE "${_inc}")
            get_filename_component(_inc "${_inc}" ABSOLUTE BASE_DIR "${INGRID_REPO_ROOT}")
        endif()
        list(APPEND INGRID_RTL_INCLUDE_DIRS "${_inc}")
    else()
        if(NOT IS_ABSOLUTE "${_line}")
            get_filename_component(_line "${_line}" ABSOLUTE BASE_DIR "${INGRID_REPO_ROOT}")
        endif()
        list(APPEND INGRID_RTL_SOURCES "${_line}")
    endif()
endforeach()

if(NOT INGRID_RTL_SOURCES)
    message(FATAL_ERROR "No SystemVerilog sources found in '${INGRID_VERILOG_FLIST}'")
endif()

find_package(verilator HINTS "${VERILATOR_ROOT}" "$ENV{VERILATOR_ROOT}" REQUIRED)
find_package(fmt CONFIG REQUIRED)

# Separate Verilated RTL into its own static library so strict compiler
# warnings and clang-tidy apply only to our C++20 harness sources.
add_library(ingrid_fabric_rtl STATIC)

set(_verilate_extra_args "")
if(INGRID_RTL_INCLUDE_DIRS)
    list(APPEND _verilate_extra_args INCLUDE_DIRS ${INGRID_RTL_INCLUDE_DIRS})
endif()
if(INGRID_SIM_TRACE)
    list(APPEND _verilate_extra_args TRACE_VCD)
endif()

verilate(ingrid_fabric_rtl
    SOURCES ${INGRID_RTL_SOURCES}
    PREFIX Vingrid_fabric_sim_top
    TOP_MODULE ingrid_fabric_sim_top
    ${_verilate_extra_args}
    VERILATOR_ARGS --timing -Wno-fatal
)

# Expose Verilator and Verilated generated headers as SYSTEM includes to
# consumers and compile_commands.json.
get_target_property(_rtl_include_dirs ingrid_fabric_rtl INTERFACE_INCLUDE_DIRECTORIES)
if(_rtl_include_dirs)
    set_target_properties(ingrid_fabric_rtl PROPERTIES
        INTERFACE_SYSTEM_INCLUDE_DIRECTORIES "${_rtl_include_dirs}"
    )
endif()

add_executable(ingrid_fabric_sim
    ingrid_fabric_sim.cpp
    sim_protocol.hpp
)

if(INGRID_SIM_COSIM)
    if(NOT INGRID_SPIKE_PREFIX)
        message(FATAL_ERROR
            "INGRID_SIM_COSIM=ON requires -DINGRID_SPIKE_PREFIX=<spike install prefix>")
    endif()
    # Spike's build installs its headers flat under <prefix>/include/riscv and
    # generates config.h in the build tree; toolchain/install-spike.sh stages
    # that alongside them. Prefer the static archives so the simulator binary
    # stays self-contained (no runtime rpath into the Spike install).
    find_path(INGRID_SPIKE_INCLUDE_DIR
        NAMES riscv/processor.h
        PATHS "${INGRID_SPIKE_PREFIX}/include"
        NO_DEFAULT_PATH REQUIRED)
    find_file(INGRID_SPIKE_LIBRISCV
        NAMES libriscv.a
        PATHS "${INGRID_SPIKE_PREFIX}/lib"
        NO_DEFAULT_PATH REQUIRED)
    find_file(INGRID_SPIKE_LIBSOFTFLOAT
        NAMES libsoftfloat.a
        PATHS "${INGRID_SPIKE_PREFIX}/lib"
        NO_DEFAULT_PATH REQUIRED)
    find_file(INGRID_SPIKE_LIBDISASM
        NAMES libdisasm.a
        PATHS "${INGRID_SPIKE_PREFIX}/lib"
        NO_DEFAULT_PATH REQUIRED)
    find_file(INGRID_SPIKE_LIBFDT
        NAMES libfdt.a
        PATHS "${INGRID_SPIKE_PREFIX}/lib"
        NO_DEFAULT_PATH REQUIRED)

    target_sources(ingrid_fabric_sim PRIVATE spike_cosim.cpp spike_cosim.hpp)
    target_compile_definitions(ingrid_fabric_sim PRIVATE INGRID_SIM_COSIM=1)
    # Spike headers are third-party C++11 sources: keep them out of our strict
    # warning/clang-tidy surface exactly like the Verilated RTL includes.
    target_include_directories(ingrid_fabric_sim SYSTEM PRIVATE
        "${INGRID_SPIKE_INCLUDE_DIR}"
        "${INGRID_SPIKE_INCLUDE_DIR}/riscv"
    )
    target_link_libraries(ingrid_fabric_sim PRIVATE
        "${INGRID_SPIKE_LIBRISCV}"
        "${INGRID_SPIKE_LIBDISASM}"
        "${INGRID_SPIKE_LIBSOFTFLOAT}"
        "${INGRID_SPIKE_LIBFDT}"
        pthread
    )
endif()

target_compile_features(ingrid_fabric_sim PRIVATE cxx_std_20)
target_include_directories(ingrid_fabric_sim
    PRIVATE
        "${INGRID_GENERATED_DIR}"
        "${CMAKE_CURRENT_SOURCE_DIR}"
)
target_compile_definitions(ingrid_fabric_sim
    PRIVATE
        VM_TRACE=$<BOOL:${INGRID_SIM_TRACE}>
)
target_compile_options(ingrid_fabric_sim
    PRIVATE
        -Wall
        -Wextra
        -Wpedantic
        -Wshadow
        -Wconversion
        -Werror
)
target_link_libraries(ingrid_fabric_sim
    PRIVATE
        ingrid_fabric_rtl
        fmt::fmt
)
