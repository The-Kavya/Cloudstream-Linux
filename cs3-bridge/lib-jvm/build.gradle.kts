import org.jetbrains.kotlin.gradle.dsl.JvmTarget
import org.jetbrains.kotlin.gradle.tasks.KotlinJvmCompile

plugins {
    kotlin("multiplatform")
    kotlin("plugin.serialization")
}

java {
    toolchain {
        languageVersion.set(JavaLanguageVersion.of(17))
    }
}

tasks.withType<KotlinJvmCompile>().configureEach {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_11)
    }
}

kotlin {
    applyDefaultHierarchyTemplate()
    jvm()

    compilerOptions {
        freeCompilerArgs.addAll(
            "-Xexpect-actual-classes",
            "-opt-in=com.lagradost.cloudstream3.InternalAPI",
            "-opt-in=com.lagradost.cloudstream3.Prerelease",
            "-opt-in=kotlin.time.ExperimentalTime",
            "-opt-in=kotlin.uuid.ExperimentalUuidApi"
        )
    }

    sourceSets {
        val commonMain by getting {
            kotlin.srcDirs(
                "upstream-library/commonMain/kotlin",
                "src/commonMain/kotlin"
            )
            dependencies {
                api("androidx.annotation:annotation:1.10.0")
                api("com.fasterxml.jackson.module:jackson-module-kotlin:2.13.1")
                api("org.jsoup:jsoup:1.22.1")
                api("org.jetbrains.kotlinx:atomicfu:0.33.0")
                api("org.jetbrains.kotlinx:kotlinx-coroutines-core:1.11.0")
                api("org.jetbrains.kotlinx:kotlinx-datetime:0.8.0")
                api("org.jetbrains.kotlinx:kotlinx-io-core:0.9.1")
                api("org.jetbrains.kotlinx:kotlinx-serialization-json:1.13.0")
                api("com.fleeksoft.ksoup:ksoup:0.2.6")
                api("io.ktor:ktor-http:3.5.0")
                api("com.github.Blatzar:NiceHttp:0.4.18")
                api("org.mozilla:rhino:1.8.1")
                api("dev.whyoleg.cryptography:cryptography-core:0.6.0")
                api("dev.whyoleg.cryptography:cryptography-provider-optimal:0.6.0")
            }
        }

        val jvmCommonMain by creating {
            dependsOn(commonMain)
            kotlin.srcDir("upstream-library/jvmCommonMain/kotlin")
            dependencies {
                api("org.jetbrains.kotlin:kotlin-reflect:2.4.0")
                api("com.github.teamnewpipe:NewPipeExtractor:v0.26.3")
            }
        }

        val jvmMain by getting {
            dependsOn(jvmCommonMain)
            kotlin.srcDirs(
                "upstream-library/jvmMain/kotlin",
                "src/jvmMain/kotlin"
            )
        }
    }
}
