fn main() {
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("macos") {
        return;
    }

    println!("cargo:rerun-if-changed=src/emergency.m");
    cc::Build::new()
        .file("src/emergency.m")
        .flag("-fobjc-arc")
        .flag("-fobjc-arc-exceptions")
        .compile("deskweave_macos_emergency");
    for framework in [
        "AppKit",
        "Carbon",
        "CoreGraphics",
        "Foundation",
        "CoreFoundation",
    ] {
        println!("cargo:rustc-link-lib=framework={framework}");
    }
    println!("cargo:rustc-link-lib=objc");
}
