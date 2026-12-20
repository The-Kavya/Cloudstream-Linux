import org.jetbrains.kotlin.gradle.dsl.JvmTarget
import org.jetbrains.kotlin.gradle.tasks.KotlinCompile

plugins {
    kotlin("jvm")
    application
}

java {
    toolchain {
        languageVersion.set(JavaLanguageVersion.of(17))
    }
    sourceCompatibility = JavaVersion.VERSION_11
    targetCompatibility = JavaVersion.VERSION_11
}

tasks.withType<KotlinCompile>().configureEach {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_11)
        freeCompilerArgs.addAll(
            "-opt-in=com.lagradost.cloudstream3.InternalAPI",
            "-opt-in=com.lagradost.cloudstream3.Prerelease"
        )
    }
}

dependencies {
    implementation(project(":lib-jvm"))
    implementation("org.json:json:20261213")
    implementation(fileTree("../tools/dex-tools-v2.4/lib") { include("*.jar") })
}

application {
    mainClass.set("com.cloudstreamlinux.bridge.Cs3BridgeMainKt")
}

tasks.register<Sync>("distLibs") {
    from(configurations.runtimeClasspath)
    from(tasks.jar)
    into(layout.projectDirectory.dir("dist/libs"))
}
