CC      = gcc
CFLAGS  = -O2 -march=native -Wall -Wextra -fPIC -std=c99
LDFLAGS = -shared -lm
TARGET  = power_flow.so
SRC     = power_flow.c

.PHONY: all clean test

all: $(TARGET)

$(TARGET): $(SRC) power_flow.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $<
	@echo "[OK] Built $(TARGET)"

clean:
	rm -f $(TARGET) test_pf

test: $(TARGET)
	$(CC) $(CFLAGS) -DTEST_MAIN -o test_pf $(SRC) -lm
	./test_pf
