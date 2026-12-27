fn main() {
    println!("cargo:rerun-if-changed=../assets/icon.ico");
    println!("cargo:rerun-if-changed=chitose.rc");
    embed_resource::compile("chitose.rc", embed_resource::NONE)
        .manifest_optional()
        .expect("embed Chitose window icon");
}
