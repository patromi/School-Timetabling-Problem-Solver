# Makefile for compiling the ITC-2011 GOAL solver (Fonseca et al.) on Linux/WSL
# Fetches upstream georgehgfonseca/itcgoal on demand, compiles bundled KHE C sources
# from source (replacing stale prebuilt objects), and uses expat_shim so no
# system libexpat-dev header is required.

ITCGOAL_URL ?= https://github.com/georgehgfonseca/itcgoal.git
SRC_DIR     ?= $(CURDIR)/src
ST_DIR      ?= $(SRC_DIR)/stt_heur/stt_heur
KHE_C_DIR   ?= $(ST_DIR)/khe
BUILD_DIR   ?= $(CURDIR)/build
BIN_DIR     ?= $(CURDIR)/bin
SHIM_DIR    ?= $(CURDIR)/expat_shim

CC      ?= gcc
CXX     ?= g++
CFLAGS  ?= -std=c99 -pthread -O2 -w -I$(SHIM_DIR)
CXXFLAGS ?= -O2 -fpermissive -w -I$(ST_DIR) -I$(SHIM_DIR)
LDFLAGS ?= -lm -lpthread -ldl

KHE_SRCS := $(filter-out $(KHE_C_DIR)/khe_main.c, $(wildcard $(KHE_C_DIR)/*.c))
KHE_OBJS := $(patsubst $(KHE_C_DIR)/%.c, $(BUILD_DIR)/khe/%.o, $(KHE_SRCS))
CPP_SRCS := $(ST_DIR)/config.cpp $(ST_DIR)/heuristics.cpp $(ST_DIR)/moves.cpp $(ST_DIR)/main.cpp
CPP_OBJS := $(patsubst $(ST_DIR)/%.cpp, $(BUILD_DIR)/%.o, $(CPP_SRCS))
SHIM_OBJ := $(BUILD_DIR)/expat_dl.o
TARGET   := $(BIN_DIR)/goal

.PHONY: all fetch patch build clean distclean help

all: build

help:
	@echo "Available targets:"
	@echo "  make build      - Fetches, patches, and compiles bin/goal"
	@echo "  make fetch      - Clones georgehgfonseca/itcgoal (depth 1)"
	@echo "  make patch      - Applies standalone XHSTT patch to main.cpp"
	@echo "  make clean      - Removes build/ and bin/"
	@echo "  make distclean  - Removes src/, build/, and bin/"

$(SRC_DIR)/.git:
	@echo "==> Cloning $(ITCGOAL_URL)..."
	git clone --depth 1 "$(ITCGOAL_URL)" "$(SRC_DIR)"

fetch: $(SRC_DIR)/.git

patch: $(SRC_DIR)/.git
	python3 "$(CURDIR)/patch_main.py" "$(ST_DIR)/main.cpp"

$(BUILD_DIR)/khe/%.o: $(KHE_C_DIR)/%.c
	@mkdir -p "$(dir $@)"
	$(CC) $(CFLAGS) -c "$<" -o "$@"

$(BUILD_DIR)/%.o: $(ST_DIR)/%.cpp
	@mkdir -p "$(dir $@)"
	$(CXX) $(CXXFLAGS) -c "$<" -o "$@"

$(SHIM_OBJ): $(SHIM_DIR)/expat_dl.c $(SHIM_DIR)/expat.h
	@mkdir -p "$(dir $@)"
	$(CC) $(CFLAGS) -c "$<" -o "$@"

build: patch $(KHE_OBJS) $(CPP_OBJS) $(SHIM_OBJ)
	@mkdir -p "$(BIN_DIR)"
	$(CXX) $(CXXFLAGS) $(CPP_OBJS) $(KHE_OBJS) $(SHIM_OBJ) -o "$(TARGET)" $(LDFLAGS)
	chmod +x "$(TARGET)"
	@echo "==> Built $(TARGET)"

clean:
	rm -rf "$(BUILD_DIR)" "$(BIN_DIR)"

distclean: clean
	rm -rf "$(SRC_DIR)"
