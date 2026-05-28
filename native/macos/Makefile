# Build the DiscoverySaver.saver bundle from Swift sources with swiftc — no
# Xcode project needed (just Xcode Command Line Tools). `make install` drops it
# into ~/Library/Screen Savers/.

NAME    = DiscoverySaver
BUNDLE  = $(NAME).saver
ARCH   := $(shell uname -m)
TARGET  = $(ARCH)-apple-macos11.0
SDK    := $(shell xcrun --show-sdk-path --sdk macosx)
SOURCES = $(wildcard Sources/*.swift)
HALSRC  = ../../hal.html

.PHONY: build install clean

build:
	rm -rf "$(BUNDLE)"
	mkdir -p "$(BUNDLE)/Contents/MacOS" "$(BUNDLE)/Contents/Resources"
	cp Info.plist "$(BUNDLE)/Contents/Info.plist"
	cp "$(HALSRC)" "$(BUNDLE)/Contents/Resources/hal.html"
	xcrun swiftc $(SOURCES) \
	  -o "$(BUNDLE)/Contents/MacOS/$(NAME)" \
	  -module-name $(NAME) \
	  -sdk "$(SDK)" -target $(TARGET) \
	  -emit-library -Xlinker -bundle \
	  -framework ScreenSaver -framework WebKit -framework AppKit
	@echo "built $(BUNDLE) for $(ARCH)"

# Build a universal (arm64 + x86_64) binary, e.g. for distribution.
universal:
	rm -rf "$(BUNDLE)" build-arm64 build-x86_64
	mkdir -p "$(BUNDLE)/Contents/MacOS" "$(BUNDLE)/Contents/Resources" build-arm64 build-x86_64
	cp Info.plist "$(BUNDLE)/Contents/Info.plist"
	cp "$(HALSRC)" "$(BUNDLE)/Contents/Resources/hal.html"
	xcrun swiftc $(SOURCES) -o build-arm64/$(NAME)  -module-name $(NAME) -sdk "$(SDK)" -target arm64-apple-macos11.0  -emit-library -Xlinker -bundle -framework ScreenSaver -framework WebKit -framework AppKit
	xcrun swiftc $(SOURCES) -o build-x86_64/$(NAME) -module-name $(NAME) -sdk "$(SDK)" -target x86_64-apple-macos11.0 -emit-library -Xlinker -bundle -framework ScreenSaver -framework WebKit -framework AppKit
	lipo -create build-arm64/$(NAME) build-x86_64/$(NAME) -output "$(BUNDLE)/Contents/MacOS/$(NAME)"
	rm -rf build-arm64 build-x86_64
	@echo "built universal $(BUNDLE)"

install: build
	rm -rf "$(HOME)/Library/Screen Savers/$(BUNDLE)"
	cp -R "$(BUNDLE)" "$(HOME)/Library/Screen Savers/"
	@echo "installed to ~/Library/Screen Savers/$(BUNDLE)"

clean:
	rm -rf "$(BUNDLE)" build-arm64 build-x86_64
