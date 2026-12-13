package com.lagradost.cloudstream3.plugins

import com.fasterxml.jackson.annotation.JsonProperty
import com.lagradost.cloudstream3.app
import com.lagradost.cloudstream3.mvvm.safeAsync
import com.lagradost.cloudstream3.ui.settings.extensions.RepositoryData
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit

@Serializable
data class Repository(
    @JsonProperty("iconUrl") @SerialName("iconUrl") val iconUrl: String? = null,
    @JsonProperty("name") @SerialName("name") val name: String = "",
    @JsonProperty("description") @SerialName("description") val description: String? = null,
    @JsonProperty("manifestVersion") @SerialName("manifestVersion") val manifestVersion: Int = 1,
    @JsonProperty("pluginLists") @SerialName("pluginLists") val pluginLists: List<String> = emptyList(),
)

object RepositoryManager {
    val savedRepositories = CopyOnWriteArrayList<RepositoryData>()

    fun getRepositories(): Array<RepositoryData> {
        return savedRepositories.toTypedArray()
    }

    suspend fun addRepository(repository: RepositoryData) {
        if (repository.url.isBlank()) return
        if (savedRepositories.none { it.url == repository.url }) {
            savedRepositories.add(repository)
        }
    }

    fun setRepositories(repos: List<RepositoryData>) {
        savedRepositories.clear()
        savedRepositories.addAll(repos)
    }

    suspend fun parseRepoUrl(url: String): String? {
        val fixedUrl = url.trim()
        return if (fixedUrl.startsWith("http://") || fixedUrl.startsWith("https://")) {
            fixedUrl
        } else if (fixedUrl.startsWith("cloudstreamrepo://") || fixedUrl.startsWith("https://cs.repo/")) {
            val cleaned = fixedUrl.replace(Regex("^(cloudstreamrepo://)|(https://cs\\.repo/\\??)"), "")
            if (cleaned.startsWith("http://") || cleaned.startsWith("https://")) cleaned else "https://$cleaned"
        } else if (fixedUrl.matches(Regex("^[a-zA-Z0-9!_-]+$"))) {
            safeAsync {
                val target = if (fixedUrl.startsWith("!")) {
                    "https://py.md/${fixedUrl.removePrefix("!")}"
                } else {
                    "https://cutt.ly/$fixedUrl"
                }
                val conn = (URL(target).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = false
                    setRequestProperty("User-Agent", "Mozilla/5.0")
                    connectTimeout = 10000
                    readTimeout = 10000
                }
                val loc = conn.getHeaderField("Location")
                if (loc.isNullOrBlank() || loc.endsWith("/404")) null else loc
            }
        } else null
    }

    suspend fun parseRepository(url: String): Repository? {
        return safeAsync {
            val resolved = parseRepoUrl(url) ?: url
            app.get(resolved, cacheTime = 15, cacheUnit = TimeUnit.MINUTES)
                .parsedSafe<Repository>()
        }
    }
}
