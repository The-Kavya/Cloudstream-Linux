package com.cloudstreamlinux.bridge

import android.content.Context
import com.fasterxml.jackson.annotation.JsonAutoDetect
import com.fasterxml.jackson.annotation.PropertyAccessor
import com.fasterxml.jackson.core.Version
import com.fasterxml.jackson.databind.AnnotationIntrospector
import com.fasterxml.jackson.databind.BeanDescription
import com.fasterxml.jackson.databind.DeserializationConfig
import com.fasterxml.jackson.databind.DeserializationContext
import com.fasterxml.jackson.databind.DeserializationFeature
import com.fasterxml.jackson.databind.JsonNode
import com.fasterxml.jackson.databind.ObjectMapper
import com.fasterxml.jackson.databind.SerializationFeature
import com.fasterxml.jackson.databind.cfg.MapperConfig
import com.fasterxml.jackson.databind.deser.BeanDeserializerFactory
import com.fasterxml.jackson.databind.deser.DefaultDeserializationContext
import com.fasterxml.jackson.databind.deser.ValueInstantiator
import com.fasterxml.jackson.databind.deser.ValueInstantiators
import com.fasterxml.jackson.databind.cfg.DeserializerFactoryConfig
import com.fasterxml.jackson.databind.introspect.Annotated
import com.fasterxml.jackson.databind.introspect.AnnotatedMember
import com.fasterxml.jackson.databind.introspect.JacksonAnnotationIntrospector
import com.fasterxml.jackson.databind.module.SimpleModule
import com.fasterxml.jackson.module.kotlin.jacksonObjectMapper
import com.lagradost.cloudstream3.mapper as cloudstreamMapper
import com.googlecode.dex2jar.tools.Dex2jarCmd
import com.lagradost.cloudstream3.*
import com.lagradost.cloudstream3.plugins.BasePlugin
import com.lagradost.cloudstream3.plugins.Plugin
import com.lagradost.cloudstream3.plugins.RepositoryManager
import com.lagradost.cloudstream3.ui.settings.extensions.RepositoryData
import com.lagradost.cloudstream3.utils.*
import com.lagradost.cloudstream3.utils.AppUtils.parseJson
import com.lagradost.cloudstream3.utils.AppUtils.toJson
import com.lagradost.nicehttp.ResponseParser
import kotlinx.coroutines.*
import sun.misc.Unsafe
import java.io.*
import java.lang.reflect.Field
import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.InetAddress
import java.net.URL
import java.net.URLClassLoader
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import okhttp3.Cache
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.Dns
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.dnsoverhttps.DnsOverHttps
import java.util.zip.ZipEntry
import java.util.zip.ZipFile
import java.util.zip.ZipOutputStream
import kotlin.reflect.KClass

data class LoadedPluginEntry(
    val filePath: String,
    val name: String,
    val version: Int,
    val plugin: BasePlugin,
    val classLoader: URLClassLoader,
    val providers: List<MainAPI>,
)

object UnsafeAllocator {
    private val unsafe: Unsafe? = runCatching {
        val f: Field = Unsafe::class.java.getDeclaredField("theUnsafe")
        f.isAccessible = true
        f.get(null) as Unsafe
    }.getOrNull()

    fun allocate(cls: Class<*>): Any? = unsafe?.allocateInstance(cls)
}

object Cs3Bridge {
    private val mapper = jacksonObjectMapper().apply {
        disable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES)
        disable(SerializationFeature.FAIL_ON_EMPTY_BEANS)
    }

    // Fallback mapper without KotlinModule for DEX-converted local/obfuscated Kotlin classes
    private val fallbackMapper = ObjectMapper().apply {
        disable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES)
        setVisibility(PropertyAccessor.ALL, JsonAutoDetect.Visibility.ANY)
        setVisibility(PropertyAccessor.FIELD, JsonAutoDetect.Visibility.ANY)
        registerModule(object : SimpleModule() {
            override fun setupModule(context: SetupContext) {
                super.setupModule(context)
                context.addValueInstantiators(object : ValueInstantiators.Base() {
                    override fun findValueInstantiator(
                        config: DeserializationConfig,
                        beanDesc: BeanDescription,
                        defaultInstantiator: ValueInstantiator
                    ): ValueInstantiator {
                        if (defaultInstantiator.canCreateUsingDefault()) return defaultInstantiator
                        val cls = beanDesc.beanClass
                        return object : ValueInstantiator.Base(cls) {
                            override fun canCreateUsingDefault(): Boolean = true
                            override fun createUsingDefault(ctxt: DeserializationContext): Any {
                                return runCatching {
                                    val c = cls.getDeclaredConstructor()
                                    c.isAccessible = true
                                    c.newInstance()
                                }.getOrElse {
                                    UnsafeAllocator.allocate(cls) ?: throw it
                                }
                            }
                        }
                    }
                })
            }
        })
    }

    private fun createUnsafe(cls: Class<*>): Any {
        return runCatching {
            val c = cls.getDeclaredConstructor()
            c.isAccessible = true
            c.newInstance()
        }.getOrElse {
            UnsafeAllocator.allocate(cls) ?: throw it
        }
    }

    private fun makeFallbackInstantiator(cls: Class<*>): ValueInstantiator {
        return object : ValueInstantiator.Base(cls) {
            override fun canCreateUsingDefault(): Boolean = true
            override fun createUsingDefault(ctxt: DeserializationContext): Any = createUnsafe(cls)
        }
    }

    private class SafeAnnotationIntrospector(
        private val delegate: AnnotationIntrospector
    ) : JacksonAnnotationIntrospector() {
        override fun version(): Version = delegate.version()

        override fun hasRequiredMarker(m: AnnotatedMember): Boolean? {
            return try {
                delegate.hasRequiredMarker(m)
            } catch (_: Throwable) {
                super.hasRequiredMarker(m)
            }
        }

        override fun findImplicitPropertyName(member: AnnotatedMember): String? {
            return try {
                delegate.findImplicitPropertyName(member)
            } catch (_: Throwable) {
                super.findImplicitPropertyName(member)
            }
        }

        override fun findCreatorAnnotation(config: MapperConfig<*>?, a: Annotated?): com.fasterxml.jackson.annotation.JsonCreator.Mode? {
            return try {
                delegate.findCreatorAnnotation(config, a)
            } catch (_: Throwable) {
                super.findCreatorAnnotation(config, a)
            }
        }

        override fun findNameForDeserialization(a: Annotated?): com.fasterxml.jackson.databind.PropertyName? {
            return try {
                delegate.findNameForDeserialization(a)
            } catch (_: Throwable) {
                super.findNameForDeserialization(a)
            }
        }

        override fun findNameForSerialization(a: Annotated?): com.fasterxml.jackson.databind.PropertyName? {
            return try {
                delegate.findNameForSerialization(a)
            } catch (_: Throwable) {
                super.findNameForSerialization(a)
            }
        }
    }

    private fun installSafeResponseParser() {
        // Patch the global Cloudstream Jackson mapper so DEX-converted local classes work without KotlinReflectionInternalError
        val origDeser = cloudstreamMapper.deserializationConfig.annotationIntrospector
        val origSer = cloudstreamMapper.serializationConfig.annotationIntrospector
        cloudstreamMapper.setAnnotationIntrospectors(
            SafeAnnotationIntrospector(origDeser),
            SafeAnnotationIntrospector(origSer)
        )
        cloudstreamMapper.setVisibility(PropertyAccessor.FIELD, JsonAutoDetect.Visibility.ANY)

        // Wrap ValueInstantiators in BeanDeserializerFactory so KotlinModule never crashes on DEX local classes
        runCatching {
            val existingFactory = cloudstreamMapper.deserializationContext.factory as BeanDeserializerFactory
            val existingList = existingFactory.factoryConfig.valueInstantiators().toList()
            val safeInstantiators = object : ValueInstantiators {
                override fun findValueInstantiator(
                    config: DeserializationConfig,
                    beanDesc: BeanDescription,
                    defaultInstantiator: ValueInstantiator
                ): ValueInstantiator {
                    val cls = beanDesc.beanClass
                    var current = defaultInstantiator
                    for (vi in existingList) {
                        current = try {
                            vi.findValueInstantiator(config, beanDesc, current)
                        } catch (_: Throwable) {
                            return makeFallbackInstantiator(cls)
                        }
                    }
                    // Wrap returned instantiator so runtime kotlin-reflect errors also fall back safely
                    val wrapped = current
                    return object : ValueInstantiator.Base(cls) {
                        override fun canInstantiate(): Boolean = true
                        override fun canCreateUsingDefault(): Boolean = wrapped.canCreateUsingDefault() || cls.name.contains("$")
                        override fun canCreateFromObjectWith(): Boolean = wrapped.canCreateFromObjectWith()
                        override fun getFromObjectArguments(config: DeserializationConfig): Array<com.fasterxml.jackson.databind.deser.SettableBeanProperty>? {
                            return try {
                                wrapped.getFromObjectArguments(config)
                            } catch (_: Throwable) {
                                null
                            }
                        }
                        override fun createUsingDefault(ctxt: DeserializationContext): Any {
                            return try {
                                if (wrapped.canCreateUsingDefault()) wrapped.createUsingDefault(ctxt)
                                else createUnsafe(cls)
                            } catch (_: Throwable) {
                                createUnsafe(cls)
                            }
                        }
                        override fun createFromObjectWith(ctxt: DeserializationContext, args: Array<out Any?>): Any {
                            return try {
                                wrapped.createFromObjectWith(ctxt, args)
                            } catch (_: Throwable) {
                                createUnsafe(cls)
                            }
                        }
                    }
                }
            }
            val newCfg = DeserializerFactoryConfig().withValueInstantiators(safeInstantiators)
            val newFactory = existingFactory.withConfig(newCfg)
            val f = ObjectMapper::class.java.getDeclaredField("_deserializationContext")
            f.isAccessible = true
            f.set(cloudstreamMapper, DefaultDeserializationContext.Impl(newFactory))
        }

        val safeParser = object : ResponseParser {
            override fun <T : Any> parse(text: String, kClass: KClass<T>): T {
                return try {
                    parseJson(text, kClass)
                } catch (t: Throwable) {
                    fallbackMapper.readValue(text, kClass.java)
                }
            }

            override fun <T : Any> parseSafe(text: String, kClass: KClass<T>): T? {
                return try {
                    parse(text, kClass)
                } catch (_: Throwable) {
                    null
                }
            }

            override fun writeValueAsString(obj: Any): String {
                return obj.toJson()
            }
        }
        app.responseParser = safeParser
        insecureApp.responseParser = safeParser

        // Speed up plugin HTTP requests: prefer IPv4 (avoids Linux IPv6 20s stall), larger pool & concurrency, tight timeouts
        applyNetworkSettings("none", false)
    }

    @Volatile
    private var githubProxyEnabled: Boolean = false
    private val dataDir = File(
        System.getProperty(
            "cloudstream.data.dir",
            System.getProperty("user.home") + File.separator + ".local" + File.separator + "share" + File.separator + "cloudstream-linux"
        )
    )
    private val httpCacheDir = File(dataDir, "http_cache")
    private val sharedHttpCache = Cache(httpCacheDir, 16L * 1024 * 1024)
    private val fastPool = ConnectionPool(32, 5, TimeUnit.MINUTES)
    private val fastDispatcher = Dispatcher().apply {
        maxRequests = 64
        maxRequestsPerHost = 12
    }

    fun applyNetworkSettings(dohProvider: String, githubProxy: Boolean) {
        githubProxyEnabled = githubProxy
        runCatching {
            val ipv4FirstDns = object : Dns {
                override fun lookup(hostname: String): List<InetAddress> {
                    return Dns.SYSTEM.lookup(hostname).sortedBy { if (it is Inet4Address) 0 else 1 }
                }
            }
            val dohEndpoint = when (dohProvider.lowercase()) {
                "cloudflare" -> "https://cloudflare-dns.com/dns-query" to listOf("1.1.1.1", "1.0.0.1")
                "google" -> "https://dns.google/dns-query" to listOf("8.8.8.8", "8.8.4.4")
                "quad9" -> "https://dns.quad9.net/dns-query" to listOf("9.9.9.9", "149.112.112.112")
                "adguard" -> "https://dns.adguard-dns.com/dns-query" to listOf("94.140.14.14", "94.140.15.15")
                else -> null
            }
            val dnsCache = ConcurrentHashMap<String, Pair<Long, List<InetAddress>>>()
            val rawDns: Dns = if (dohEndpoint != null) {
                val bootstrap = okhttp3.OkHttpClient.Builder()
                    .cache(sharedHttpCache)
                    .connectTimeout(4, TimeUnit.SECONDS)
                    .readTimeout(4, TimeUnit.SECONDS)
                    .build()
                val doh = DnsOverHttps.Builder()
                    .client(bootstrap)
                    .url(dohEndpoint.first.toHttpUrl())
                    .bootstrapDnsHosts(dohEndpoint.second.map { InetAddress.getByName(it) })
                    .build()
                object : Dns {
                    override fun lookup(hostname: String): List<InetAddress> {
                        val res = runCatching { doh.lookup(hostname) }.getOrNull()
                        return if (!res.isNullOrEmpty()) res else ipv4FirstDns.lookup(hostname)
                    }
                }
            } else {
                ipv4FirstDns
            }
            val effectiveDns = object : Dns {
                override fun lookup(hostname: String): List<InetAddress> {
                    val now = System.currentTimeMillis()
                    val cached = dnsCache[hostname]
                    if (cached != null && now - cached.first < 600_000L) {
                        return cached.second
                    }
                    val resolved = rawDns.lookup(hostname)
                    if (resolved.isNotEmpty()) {
                        dnsCache[hostname] = now to resolved
                    }
                    return resolved
                }
            }
            fun tune(client: okhttp3.OkHttpClient): okhttp3.OkHttpClient = client.newBuilder()
                .dns(effectiveDns)
                .cache(sharedHttpCache)
                .connectionPool(fastPool)
                .dispatcher(fastDispatcher)
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(35, TimeUnit.SECONDS)
                .writeTimeout(15, TimeUnit.SECONDS)
                .callTimeout(45, TimeUnit.SECONDS)
                .build()
            app.baseClient = tune(app.baseClient)
            app.defaultTimeOut = 35L
            insecureApp.baseClient = tune(insecureApp.baseClient)
            insecureApp.defaultTimeOut = 35L
        }
    }

    private fun maybeProxyGithub(url: String): String {
        if (!githubProxyEnabled) return url
        val m1 = Regex("^https?://raw\\.githubusercontent\\.com/([^/]+)/([^/]+)/refs/heads/([^/]+)/(.+)$").matchEntire(url)
        if (m1 != null) {
            val (owner, repo, branch, path) = m1.destructured
            return "https://cdn.jsdelivr.net/gh/$owner/$repo@$branch/$path"
        }
        val m2 = Regex("^https?://raw\\.githubusercontent\\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$").matchEntire(url)
        if (m2 != null) {
            val (owner, repo, branch, path) = m2.destructured
            return "https://cdn.jsdelivr.net/gh/$owner/$repo@$branch/$path"
        }
        return url
    }

    private val pluginsDir = File(dataDir, "plugins").apply { mkdirs() }
    private val jarCacheDir = File(dataDir, "plugin_jars").apply { mkdirs() }
    private val loadedPlugins = java.util.concurrent.ConcurrentHashMap<String, LoadedPluginEntry>()
    private val convertLock = Any()
    private val pluginLocks = java.util.concurrent.ConcurrentHashMap<String, Any>()
    private val context = androidx.appcompat.app.AppCompatActivity(Context(dataDir))

    init {
        installSafeResponseParser()
    }

    fun sha256Hex(file: File): String {
        val digest = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { fis ->
            val buf = ByteArray(8192)
            while (true) {
                val n = fis.read(buf)
                if (n <= 0) break
                digest.update(buf, 0, n)
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }

    private fun runDex2JarSubprocess(dexFile: File, partJar: File) {
        val baseDir = File(System.getProperty("cloudstream.base.dir", dataDir.parentFile?.absolutePath ?: "."))
        val d2jDir = File(baseDir, "tools/dex-tools-v2.4/lib")
        val d2jJars = d2jDir.listFiles { f -> f.name.endsWith(".jar") }?.joinToString(":") { it.absolutePath }
        val bundledJava = File(baseDir, "tools/jdk-17/bin/java")
        val javaBin = if (bundledJava.exists()) bundledJava.absolutePath else "java"
        if (!d2jJars.isNullOrBlank()) {
            val proc = ProcessBuilder(
                javaBin,
                "-Xmx512m",
                "-cp",
                d2jJars,
                "com.googlecode.dex2jar.tools.Dex2jarCmd",
                "-f",
                "-o",
                partJar.absolutePath,
                dexFile.absolutePath
            ).redirectErrorStream(true).start()
            val log = proc.inputStream.bufferedReader().readText()
            val code = proc.waitFor()
            if (code != 0 || !partJar.exists()) {
                throw IllegalStateException("dex2jar failed ($code): ${log.takeLast(300)}")
            }
        } else {
            Dex2jarCmd.main("-f", "-o", partJar.absolutePath, dexFile.absolutePath)
        }
    }

    private fun jarHasClasses(jar: File): Boolean {
        if (!jar.exists() || jar.length() <= 0) return false
        return runCatching {
            ZipFile(jar).use { z ->
                z.entries().asSequence().any { !it.isDirectory && it.name.endsWith(".class") }
            }
        }.getOrDefault(false)
    }

    private fun convertCs3ToJar(cs3File: File): File = synchronized(convertLock) {
        val hash = sha256Hex(cs3File)
        val outJar = File(jarCacheDir, "$hash.jar")
        if (jarHasClasses(outJar)) return outJar
        if (outJar.exists()) outJar.delete()

        val tmpDir = File(jarCacheDir, "tmp_$hash").apply { mkdirs() }
        val dexJars = mutableListOf<File>()
        try {
            ZipFile(cs3File).use { zip ->
                val entries = zip.entries().asSequence().toList()
                val dexEntries = entries.filter { it.name.endsWith(".dex") && !it.isDirectory }
                    .sortedBy { it.name }
                if (dexEntries.isEmpty()) {
                    throw IllegalStateException("No .dex found inside ${cs3File.name}")
                }
                for ((idx, entry) in dexEntries.withIndex()) {
                    val dexFile = File(tmpDir, "classes_$idx.dex")
                    zip.getInputStream(entry).use { inp ->
                        dexFile.outputStream().use { out -> inp.copyTo(out) }
                    }
                    val partJar = File(tmpDir, "part_$idx.jar")
                    runDex2JarSubprocess(dexFile, partJar)
                    if (partJar.exists()) dexJars.add(partJar)
                }

                val tmpMerged = File(jarCacheDir, "$hash.jar.tmp")
                val seen = hashSetOf<String>()
                ZipOutputStream(FileOutputStream(tmpMerged)).use { zos ->
                    for (pj in dexJars) {
                        ZipFile(pj).use { pjZip ->
                            for (e in pjZip.entries()) {
                                if (e.isDirectory || !seen.add(e.name)) continue
                                zos.putNextEntry(ZipEntry(e.name))
                                pjZip.getInputStream(e).use { it.copyTo(zos) }
                                zos.closeEntry()
                            }
                        }
                    }
                    for (e in entries) {
                        if (e.isDirectory || e.name.endsWith(".dex") || e.name.startsWith("META-INF/")) continue
                        if (!seen.add(e.name)) continue
                        zos.putNextEntry(ZipEntry(e.name))
                        zip.getInputStream(e).use { it.copyTo(zos) }
                        zos.closeEntry()
                    }
                }
                if (!tmpMerged.renameTo(outJar)) {
                    tmpMerged.copyTo(outJar, overwrite = true)
                    tmpMerged.delete()
                }
            }
        } finally {
            tmpDir.deleteRecursively()
        }
        return outJar
    }

    private fun readManifest(cs3File: File): BasePlugin.Manifest {
        ZipFile(cs3File).use { zip ->
            val entry = zip.getEntry("manifest.json")
                ?: throw IllegalStateException("manifest.json missing in ${cs3File.name}")
            val text = zip.getInputStream(entry).bufferedReader().readText()
            return mapper.readValue(text, BasePlugin.Manifest::class.java)
        }
    }

    private fun repairJarFrames(inJar: File, outJar: File): File {
        val loader = URLClassLoader(arrayOf(inJar.toURI().toURL()), this::class.java.classLoader)
        val tmpOut = File(outJar.parentFile, "${outJar.name}.repaired.tmp")
        loader.use { cl ->
            ZipFile(inJar).use { zf ->
                ZipOutputStream(FileOutputStream(tmpOut)).use { zos ->
                    for (entry in zf.entries()) {
                        if (entry.isDirectory) continue
                        val raw = zf.getInputStream(entry).use { it.readBytes() }
                        val finalBytes = if (entry.name.endsWith(".class") && raw.size > 8) {
                            runCatching {
                                val cr = org.objectweb.asm.ClassReader(raw)
                                val cw = object : org.objectweb.asm.ClassWriter(cr, org.objectweb.asm.ClassWriter.COMPUTE_FRAMES) {
                                    override fun getClassLoader(): ClassLoader = cl
                                    override fun getCommonSuperClass(type1: String, type2: String): String {
                                        return try {
                                            super.getCommonSuperClass(type1, type2)
                                        } catch (_: Throwable) {
                                            "java/lang/Object"
                                        }
                                    }
                                }
                                cr.accept(cw, org.objectweb.asm.ClassReader.SKIP_FRAMES)
                                cw.toByteArray()
                            }.getOrElse { raw }
                        } else {
                            raw
                        }
                        zos.putNextEntry(ZipEntry(entry.name))
                        zos.write(finalBytes)
                        zos.closeEntry()
                    }
                }
            }
        }
        if (!tmpOut.renameTo(outJar)) {
            tmpOut.copyTo(outJar, overwrite = true)
            tmpOut.delete()
        }
        return outJar
    }

    private fun findPluginEntryClass(jarFile: File, loader: URLClassLoader): String? {
        ZipFile(jarFile).use { zip ->
            for (e in zip.entries()) {
                if (e.isDirectory || !e.name.endsWith(".class") || e.name.contains('$')) continue
                val clsName = e.name.removeSuffix(".class").replace('/', '.')
                val cls = runCatching { Class.forName(clsName, false, loader) }.getOrNull() ?: continue
                if (BasePlugin::class.java.isAssignableFrom(cls) && !java.lang.reflect.Modifier.isAbstract(cls.modifiers)) {
                    return clsName
                }
            }
        }
        return null
    }

    private fun instantiateAndLoadPlugin(jarFile: File, classNameHint: String?, absPath: String): Triple<URLClassLoader, BasePlugin, String> {
        var currentJar = jarFile
        var repaired = false
        while (true) {
            val loader = URLClassLoader(arrayOf(currentJar.toURI().toURL()), this::class.java.classLoader)
            try {
                val className = classNameHint?.takeIf { it.isNotBlank() }
                    ?: findPluginEntryClass(currentJar, loader)
                    ?: throw IllegalStateException("pluginClassName missing in manifest.json")
                val cls = loader.loadClass(className)
                val instance = cls.getDeclaredConstructor().newInstance() as BasePlugin
                instance.filename = absPath
                if (instance is Plugin) {
                    instance.load(context)
                } else {
                    instance.load()
                }
                return Triple(loader, instance, className)
            } catch (err: Throwable) {
                if (!repaired && (err is VerifyError || err is ClassFormatError || err.cause is VerifyError || err.cause is ClassFormatError)) {
                    repaired = true
                    runCatching { loader.close() }
                    currentJar = repairJarFrames(currentJar, currentJar)
                    continue
                }
                runCatching { loader.close() }
                throw err
            }
        }
    }

    fun loadPlugin(cs3Path: String): Map<String, Any?> {
        val file = File(cs3Path).absoluteFile
        if (!file.exists()) throw FileNotFoundException("Plugin not found: $cs3Path")
        val absPath = file.absolutePath
        loadedPlugins[absPath]?.let { existing ->
            return mapOf(
                "filePath" to absPath,
                "name" to existing.name,
                "version" to existing.version,
                "providers" to existing.providers.map { serializeProvider(it) }
            )
        }

        val manifest = readManifest(file)
        val jarFile = convertCs3ToJar(file)
        val (loader, instance, _) = instantiateAndLoadPlugin(jarFile, manifest.pluginClassName, absPath)

        val added = APIHolder.allProviders.filter { it.sourcePlugin == absPath }
        val entry = LoadedPluginEntry(
            filePath = absPath,
            name = manifest.name ?: file.nameWithoutExtension,
            version = manifest.version ?: 1,
            plugin = instance,
            classLoader = loader,
            providers = added,
        )
        loadedPlugins[absPath] = entry
        return mapOf(
            "filePath" to absPath,
            "name" to entry.name,
            "version" to entry.version,
            "providers" to added.map { serializeProvider(it) }
        )
    }

    fun unloadPlugin(cs3Path: String): Map<String, Any?> {
        val absPath = File(cs3Path).absolutePath
        val entry = loadedPlugins.remove(absPath) ?: return mapOf("unloaded" to false)
        runCatching { entry.plugin.beforeUnload() }
        APIHolder.allProviders.removeAll { it.sourcePlugin == absPath }
        extractorApis.removeAll { it.sourcePlugin == absPath }
        runCatching { entry.classLoader.close() }
        return mapOf("unloaded" to true, "filePath" to absPath)
    }

    private fun resolveRedirectShortlink(url: String): String {
        val trimmed = url.trim()
        if (trimmed.startsWith("cloudstreamrepo://") || trimmed.startsWith("https://cs.repo/")) {
            val cleaned = trimmed.replace(Regex("^(cloudstreamrepo://)|(https://cs\\.repo/\\??)"), "")
            return if (cleaned.startsWith("http://") || cleaned.startsWith("https://")) cleaned else "https://$cleaned"
        }
        var current = when {
            trimmed.startsWith("http://") || trimmed.startsWith("https://") -> trimmed
            trimmed.matches(Regex("^[a-zA-Z0-9!_-]+$")) -> {
                if (trimmed.startsWith("!")) "https://py.md/${trimmed.removePrefix("!")}" else "https://cutt.ly/$trimmed"
            }
            else -> return trimmed
        }
        if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
            return current
        }
        repeat(5) {
            val conn = (URL(current).openConnection() as HttpURLConnection).apply {
                instanceFollowRedirects = false
                setRequestProperty("User-Agent", USER_AGENT)
                connectTimeout = 10000
                readTimeout = 10000
            }
            val code = conn.responseCode
            val loc = conn.getHeaderField("Location")
            conn.disconnect()
            if (code in listOf(301, 302, 303, 307, 308) && !loc.isNullOrBlank() && !loc.endsWith("/404")) {
                current = URL(URL(current), loc).toString()
            } else {
                return current
            }
        }
        return current
    }

    private fun resolveRelativeUrl(baseUrl: String, maybeRelative: String?): String {
        val s = maybeRelative?.trim().orEmpty()
        if (s.isEmpty()) return ""
        if (s.startsWith("http://") || s.startsWith("https://")) return s
        if (s.startsWith("cloudstreamrepo://")) return resolveRedirectShortlink(s)
        return runCatching { URL(URL(baseUrl), s).toString() }.getOrDefault(s)
    }

    suspend fun fetchRepo(rawUrl: String): Map<String, Any?> {
        val url = resolveRedirectShortlink(rawUrl)
        val repoText = app.get(maybeProxyGithub(url), cacheTime = 5, cacheUnit = TimeUnit.MINUTES).text.trimStart('\uFEFF').trimStart()
        if (repoText.startsWith("<")) {
            throw IllegalArgumentException("URL returned HTML instead of Cloudstream repo JSON: $url")
        }
        val repoNode = mapper.readTree(repoText)
        val rawPluginLists = repoNode["pluginLists"]?.map { it.asText() } ?: emptyList()
        val plugins = mutableListOf<Any?>()
        val listErrors = mutableListOf<String>()
        for (rawListUrl in rawPluginLists.take(25)) {
            val listUrl = resolveRelativeUrl(url, rawListUrl)
            if (listUrl.isBlank()) continue
            try {
                val listText = app.get(maybeProxyGithub(listUrl), cacheTime = 5, cacheUnit = TimeUnit.MINUTES).text.trimStart('\uFEFF').trimStart()
                if (listText.startsWith("<")) {
                    listErrors.add("$listUrl returned HTML")
                    continue
                }
                val arr = mapper.readTree(listText)
                if (arr.isArray) {
                    for (item in arr) {
                        @Suppress("UNCHECKED_CAST")
                        val map = mapper.convertValue(item, MutableMap::class.java) as MutableMap<String, Any?>
                        val rawPUrl = map["url"]?.toString()?.trim()
                        if (!rawPUrl.isNullOrBlank()) {
                            map["url"] = resolveRelativeUrl(listUrl, rawPUrl)
                        }
                        val rawIcon = map["iconUrl"]?.toString()?.trim()
                        if (!rawIcon.isNullOrBlank()) {
                            map["iconUrl"] = resolveRelativeUrl(listUrl, rawIcon)
                        }
                        plugins.add(map)
                    }
                }
            } catch (t: Throwable) {
                listErrors.add("${t.message ?: t::class.java.simpleName}")
            }
        }
        if (plugins.isEmpty() && rawPluginLists.isNotEmpty() && listErrors.isNotEmpty()) {
            throw IllegalStateException("Failed loading plugin list: ${listErrors.first()}")
        }
        return mapOf(
            "resolvedUrl" to url,
            "repository" to mapper.convertValue(repoNode, Map::class.java),
            "plugins" to plugins
        )
    }

    private fun isZipArchive(file: File): Boolean {
        if (!file.exists() || file.length() < 4) return false
        return runCatching {
            file.inputStream().use { inp ->
                inp.read() == 0x50 && inp.read() == 0x4B
            }
        }.getOrDefault(false)
    }

    suspend fun downloadAndLoadPlugin(pluginUrl: String, internalName: String, repoName: String): Map<String, Any?> {
        val cleanUrl = pluginUrl.trim()
        if (cleanUrl.isBlank()) {
            throw IllegalArgumentException("Missing download URL for $internalName")
        }
        val safeRepo = repoName.replace(Regex("[^a-zA-Z0-9._-]"), "_").ifBlank { "default" }
        val safeName = internalName.replace(Regex("[^a-zA-Z0-9._-]"), "_").ifBlank { "plugin" }
        val dir = File(pluginsDir, safeRepo).apply { mkdirs() }
        val dest = File(dir, "$safeName.cs3")
        val lock = pluginLocks.computeIfAbsent(dest.absolutePath) { Any() }

        val resp = app.get(maybeProxyGithub(cleanUrl))
        if (resp.code !in 200..299) {
            throw IllegalStateException("HTTP ${resp.code} downloading $internalName")
        }
        val tmp = File.createTempFile(safeName, ".part", dir)
        try {
            resp.body.byteStream().use { inp ->
                tmp.outputStream().use { out -> inp.copyTo(out) }
            }
            if (!isZipArchive(tmp)) {
                val preview = runCatching { tmp.readText().take(120).replace('\n', ' ') }.getOrDefault("")
                throw IllegalStateException("Invalid .cs3 file for $internalName (got non-ZIP response: $preview)")
            }
            synchronized(lock) {
                if (dest.exists()) dest.delete()
                if (!tmp.renameTo(dest)) {
                    tmp.copyTo(dest, overwrite = true)
                    tmp.delete()
                }
                unloadPlugin(dest.absolutePath)
                return loadPlugin(dest.absolutePath)
            }
        } finally {
            if (tmp.exists()) tmp.delete()
        }
    }

    private fun findProvider(name: String): MainAPI {
        return APIHolder.allProviders.firstOrNull { it.name == name }
            ?: APIHolder.allProviders.firstOrNull { it.name.equals(name, ignoreCase = true) }
            ?: throw IllegalArgumentException("Provider not loaded: $name")
    }

    private fun serializeProvider(p: MainAPI): Map<String, Any?> = mapOf(
        "name" to p.name,
        "mainUrl" to p.mainUrl,
        "lang" to p.lang,
        "hasMainPage" to p.hasMainPage,
        "hasQuickSearch" to p.hasQuickSearch,
        "hasDownloadSupport" to p.hasDownloadSupport,
        "usesWebView" to p.usesWebView,
        "supportedTypes" to p.supportedTypes.map { it.name },
        "mainPage" to p.mainPage.map {
            mapOf("name" to it.name, "data" to it.data, "horizontalImages" to it.horizontalImages)
        },
        "sourcePlugin" to p.sourcePlugin,
    )

    private fun serializeSearchResponse(s: SearchResponse): Map<String, Any?> {
        val year = when (s) {
            is MovieSearchResponse -> s.year
            is TvSeriesSearchResponse -> s.year
            is AnimeSearchResponse -> s.year
            else -> null
        }
        val otherName = (s as? AnimeSearchResponse)?.otherName
        val episodes = (s as? AnimeSearchResponse)?.episodes?.mapKeys { it.key.name }
        return mapOf(
            "name" to s.name,
            "url" to s.url,
            "apiName" to s.apiName,
            "type" to s.type?.name,
            "posterUrl" to s.posterUrl,
            "posterHeaders" to s.posterHeaders,
            "quality" to s.quality?.name,
            "score" to s.score?.toDouble(10),
            "year" to year,
            "otherName" to otherName,
            "episodes" to episodes,
        )
    }

    private fun serializeEpisode(ep: Episode, dubStatus: String? = null): Map<String, Any?> = mapOf(
        "name" to ep.name,
        "season" to ep.season,
        "episode" to ep.episode,
        "posterUrl" to ep.posterUrl,
        "description" to ep.description,
        "score" to ep.score?.toDouble(10),
        "date" to ep.date,
        "runTime" to ep.runTime,
        "data" to ep.data,
        "dubStatus" to dubStatus,
    )

    private fun serializeLoadResponse(r: LoadResponse): Map<String, Any?> {
        val base = linkedMapOf<String, Any?>(
            "name" to r.name,
            "url" to r.url,
            "uniqueUrl" to r.uniqueUrl,
            "apiName" to r.apiName,
            "type" to r.type.name,
            "posterUrl" to r.posterUrl,
            "backgroundPosterUrl" to r.backgroundPosterUrl,
            "posterHeaders" to r.posterHeaders,
            "logoUrl" to r.logoUrl,
            "year" to r.year,
            "plot" to r.plot,
            "score" to r.score?.toDouble(10),
            "tags" to r.tags,
            "duration" to r.duration,
            "contentRating" to r.contentRating,
            "comingSoon" to r.comingSoon,
            "syncData" to r.syncData,
            "trailers" to r.trailers.map {
                mapOf("url" to it.extractorUrl, "referer" to it.referer, "raw" to it.raw, "headers" to it.headers)
            },
            "actors" to r.actors?.map {
                mapOf(
                    "name" to it.actor.name,
                    "image" to it.actor.image,
                    "role" to (it.roleString ?: it.role?.name),
                    "voiceActor" to it.voiceActor?.name
                )
            },
            "recommendations" to r.recommendations?.map { serializeSearchResponse(it) },
        )

        when (r) {
            is MovieLoadResponse -> {
                base["kind"] = "movie"
                base["dataUrl"] = r.dataUrl
            }
            is LiveStreamLoadResponse -> {
                base["kind"] = "live"
                base["dataUrl"] = r.dataUrl
            }
            is TvSeriesLoadResponse -> {
                base["kind"] = "series"
                base["showStatus"] = r.showStatus?.name
                base["nextAiring"] = r.nextAiring?.let { mapOf("episode" to it.episode, "unixTime" to it.unixTime) }
                base["seasonNames"] = r.seasonNames?.map {
                    mapOf("season" to it.season, "name" to it.name, "displaySeason" to it.displaySeason)
                }
                base["episodes"] = r.episodes.map { serializeEpisode(it) }
            }
            is AnimeLoadResponse -> {
                base["kind"] = "anime"
                base["engName"] = r.engName
                base["japName"] = r.japName
                base["showStatus"] = r.showStatus?.name
                base["nextAiring"] = r.nextAiring?.let { mapOf("episode" to it.episode, "unixTime" to it.unixTime) }
                base["seasonNames"] = r.seasonNames?.map {
                    mapOf("season" to it.season, "name" to it.name, "displaySeason" to it.displaySeason)
                }
                val eps = mutableListOf<Map<String, Any?>>()
                for ((dub, list) in r.episodes) {
                    for (ep in list) eps.add(serializeEpisode(ep, dub.name))
                }
                base["episodes"] = eps
            }
            is TorrentLoadResponse -> {
                base["kind"] = "torrent"
                base["magnet"] = r.magnet
                base["torrent"] = r.torrent
            }
        }
        return base
    }

    private fun serializeLink(link: ExtractorLink): Map<String, Any?> {
        val out = linkedMapOf<String, Any?>(
            "source" to link.source,
            "name" to link.name,
            "url" to link.url,
            "referer" to link.referer,
            "quality" to link.quality,
            "headers" to link.headers,
            "type" to link.type.name,
            "isM3u8" to (link.type == ExtractorLinkType.M3U8),
            "isDash" to (link.type == ExtractorLinkType.DASH),
            "extractorData" to link.extractorData,
            "audioTracks" to link.audioTracks.map { mapOf("url" to it.url, "headers" to it.headers) },
            "isDrm" to (link is DrmExtractorLink),
        )
        if (link is DrmExtractorLink) {
            out["kid"] = link.kid
            out["key"] = link.key
            out["kty"] = link.kty
            out["licenseUrl"] = link.licenseUrl
            out["keyRequestParameters"] = link.keyRequestParameters
        }
        return out
    }

    private fun serializeSubtitle(sub: SubtitleFile): Map<String, Any?> = mapOf(
        "lang" to sub.lang,
        "langTag" to sub.langTag,
        "url" to sub.url,
        "headers" to sub.headers,
    )

    private suspend fun collectFastLinks(
        reqId: JsonNode?,
        rpcOut: PrintStream?,
        outLock: Any?,
        firstLinkTimeoutMs: Long = 30_000L,
        graceAfterFirstMs: Long = 250L,
        tailTimeoutMs: Long = 30_000L,
        runner: suspend ((SubtitleFile) -> Unit, (ExtractorLink) -> Unit) -> Boolean
    ): Map<String, Any?> {
        val links = mutableListOf<ExtractorLink>()
        val subs = mutableListOf<SubtitleFile>()
        val seenUrls = hashSetOf<String>()
        val firstArrived = CompletableDeferred<Unit>()
        val finished = CompletableDeferred<Boolean>()
        val returned = AtomicBoolean(false)

        fun emitExtra(extraLinks: List<Map<String, Any?>>, extraSubs: List<Map<String, Any?>>) {
            if (rpcOut == null || outLock == null || reqId == null) return
            val note = mapOf(
                "event" to "extra_links",
                "reqId" to reqId,
                "links" to extraLinks,
                "subtitles" to extraSubs
            )
            val json = mapper.writeValueAsString(note)
            synchronized(outLock) {
                rpcOut.println(json)
                rpcOut.flush()
            }
        }

        val bgScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val job = bgScope.launch {
            val ok = try {
                withTimeout(firstLinkTimeoutMs + tailTimeoutMs) {
                    runner(
                        { sub ->
                            val sendNow = synchronized(subs) {
                                subs.add(sub)
                                returned.get()
                            }
                            if (sendNow) emitExtra(emptyList(), listOf(serializeSubtitle(sub)))
                        },
                        { link ->
                            val isNew = synchronized(links) {
                                val u = link.url
                                if (u.isNotBlank() && seenUrls.add(u)) {
                                    links.add(link)
                                    true
                                } else false
                            }
                            if (isNew) {
                                firstArrived.complete(Unit)
                                if (returned.get()) {
                                    emitExtra(listOf(serializeLink(link)), emptyList())
                                }
                            }
                        }
                    )
                }
            } catch (_: Throwable) {
                synchronized(links) { links.isNotEmpty() }
            }
            finished.complete(ok)
        }

        // Wait until first link arrives (up to firstLinkTimeoutMs) or extraction finishes completely
        withTimeoutOrNull(firstLinkTimeoutMs) {
            kotlinx.coroutines.selects.select<Unit> {
                firstArrived.onAwait { }
                finished.onAwait { }
            }
        }
        // Brief grace window so parallel fast extractors also land before first player start
        if (!finished.isCompleted && firstArrived.isCompleted) {
            withTimeoutOrNull(graceAfterFirstMs) {
                finished.await()
            }
        }

        val initialLinks: List<Map<String, Any?>>
        val initialSubs: List<Map<String, Any?>>
        synchronized(links) {
            synchronized(subs) {
                returned.set(true)
                initialLinks = links.sortedWith(
                    compareBy<ExtractorLink> { it is DrmExtractorLink }
                        .thenByDescending { it.quality }
                ).map { serializeLink(it) }
                initialSubs = subs.map { serializeSubtitle(it) }
            }
        }
        if (finished.isCompleted) job.cancel()
        return mapOf(
            "ok" to initialLinks.isNotEmpty(),
            "partial" to (!finished.isCompleted),
            "links" to initialLinks,
            "subtitles" to initialSubs
        )
    }

    suspend fun handle(
        method: String,
        params: JsonNode,
        reqId: JsonNode? = null,
        rpcOut: PrintStream? = null,
        outLock: Any? = null
    ): Any? {
        when (method) {
            "ping" -> return mapOf(
                "ok" to true,
                "pluginsCount" to loadedPlugins.size,
                "providersCount" to APIHolder.allProviders.size,
                "reposCount" to RepositoryManager.savedRepositories.size
            )
            "set_repositories" -> {
                val arr = params["repositories"]
                val list = mutableListOf<RepositoryData>()
                if (arr != null && arr.isArray) {
                    for (item in arr) {
                        list.add(
                            RepositoryData(
                                iconUrl = item["iconUrl"]?.asText(),
                                name = item["name"]?.asText() ?: "",
                                url = item["url"]?.asText() ?: "",
                                description = item["description"]?.asText(),
                            )
                        )
                    }
                }
                RepositoryManager.setRepositories(list)
                return mapOf("count" to RepositoryManager.savedRepositories.size)
            }
            "get_repositories" -> return RepositoryManager.savedRepositories.map {
                mapOf("url" to it.url, "name" to it.name, "description" to it.description, "iconUrl" to it.iconUrl)
            }
            "set_network_settings" -> {
                val doh = params["dohProvider"]?.asText() ?: "none"
                val ghProxy = params["githubProxy"]?.asBoolean() ?: false
                applyNetworkSettings(doh, ghProxy)
                return mapOf("ok" to true, "dohProvider" to doh, "githubProxy" to ghProxy)
            }
            "fetch_repo" -> return fetchRepo(params["url"].asText())
            "download_and_load_plugin" -> return downloadAndLoadPlugin(
                params["url"].asText(),
                params["internalName"].asText(),
                params["repoName"]?.asText() ?: "default"
            )
            "load_plugin" -> return loadPlugin(params["filePath"].asText())
            "unload_plugin" -> return unloadPlugin(params["filePath"].asText())
            "list_providers" -> return APIHolder.allProviders.map { serializeProvider(it) }
            "get_main_page" -> return withTimeout(30_000) {
                val p = findProvider(params["provider"].asText())
                p.init()
                val page = params["page"]?.asInt() ?: 1
                val reqName = params["name"]?.asText() ?: p.mainPage.firstOrNull()?.name ?: ""
                val reqData = params["data"]?.asText() ?: p.mainPage.firstOrNull()?.data ?: ""
                val horiz = params["horizontal"]?.asBoolean() ?: p.mainPage.firstOrNull()?.horizontalImages ?: false
                val res = p.getMainPage(page, MainPageRequest(reqName, reqData, horiz))
                mapOf<String, Any?>(
                    "hasNext" to (res?.hasNext ?: false),
                    "items" to (res?.items?.map { list ->
                        mapOf<String, Any?>(
                            "name" to list.name,
                            "isHorizontalImages" to list.isHorizontalImages,
                            "list" to list.list.map { serializeSearchResponse(it) }
                        )
                    } ?: emptyList<Map<String, Any?>>())
                )
            }
            "search" -> return withTimeout(30_000) {
                val p = findProvider(params["provider"].asText())
                p.init()
                val query = params["query"].asText()
                val page = params["page"]?.asInt() ?: 1
                val res = p.search(query, page)
                mapOf<String, Any?>(
                    "hasNext" to (res?.hasNext ?: false),
                    "items" to (res?.items?.map { serializeSearchResponse(it) } ?: emptyList<Map<String, Any?>>())
                )
            }
            "quick_search" -> return withTimeout(15_000) {
                val p = findProvider(params["provider"].asText())
                p.init()
                val query = params["query"].asText()
                val items = p.quickSearch(query) ?: emptyList()
                mapOf("items" to items.map { serializeSearchResponse(it) })
            }
            "load" -> return withTimeout(30_000) {
                val p = findProvider(params["provider"].asText())
                p.init()
                val url = params["url"].asText()
                val res = p.load(url) ?: throw IllegalStateException("load() returned null")
                serializeLoadResponse(res)
            }
            "load_links" -> {
                val p = findProvider(params["provider"].asText())
                p.init()
                val data = params["data"].asText()
                return collectFastLinks(reqId, rpcOut, outLock) { subCb, linkCb ->
                    p.loadLinks(
                        data = data,
                        isCasting = false,
                        subtitleCallback = subCb,
                        callback = linkCb
                    )
                }
            }
            "extract_url" -> {
                val url = params["url"].asText()
                val referer = params["referer"]?.asText()
                return collectFastLinks(reqId, rpcOut, outLock) { subCb, linkCb ->
                    loadExtractor(
                        url = url,
                        referer = referer,
                        subtitleCallback = subCb,
                        callback = linkCb
                    )
                }
            }
            else -> throw IllegalArgumentException("Unknown method: $method")
        }
    }

    fun runLoop() {
        val rpcOut = PrintStream(BufferedOutputStream(FileOutputStream(FileDescriptor.out)), true, "UTF-8")
        System.setOut(System.err)

        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val outLock = Any()
        val reader = BufferedReader(InputStreamReader(System.`in`, "UTF-8"))

        while (true) {
            val line = reader.readLine() ?: break
            if (line.isBlank()) continue
            scope.launch {
                var reqId: JsonNode? = null
                val response = try {
                    val req = mapper.readTree(line)
                    reqId = req["id"]
                    val method = req["method"].asText()
                    val params = req["params"] ?: mapper.createObjectNode()
                    val result = handle(method, params, reqId, rpcOut, outLock)
                    mapOf("id" to reqId, "ok" to true, "result" to result)
                } catch (t: Throwable) {
                    t.printStackTrace(System.err)
                    mapOf(
                        "id" to reqId,
                        "ok" to false,
                        "error" to (t.message ?: t::class.java.simpleName)
                    )
                }
                val jsonLine = mapper.writeValueAsString(response)
                synchronized(outLock) {
                    rpcOut.println(jsonLine)
                    rpcOut.flush()
                }
            }
        }
    }
}

fun main() {
    Cs3Bridge.runLoop()
}
