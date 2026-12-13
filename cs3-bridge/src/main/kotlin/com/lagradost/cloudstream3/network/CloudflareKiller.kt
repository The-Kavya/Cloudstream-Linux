package com.lagradost.cloudstream3.network

import okhttp3.Headers
import okhttp3.Headers.Companion.toHeaders
import okhttp3.Interceptor
import okhttp3.Response
import java.net.URI

class CloudflareKiller : Interceptor {
    companion object {
        const val TAG = "CloudflareKiller"

        @JvmStatic
        fun parseCookieMap(cookie: String): Map<String, String> {
            return cookie.split(";").associate {
                val split = it.split("=")
                (split.getOrNull(0)?.trim() ?: "") to (split.getOrNull(1)?.trim() ?: "")
            }.filter { it.key.isNotBlank() && it.value.isNotBlank() }
        }
    }

    val savedCookies: MutableMap<String, Map<String, String>> = mutableMapOf()

    fun getCookieHeaders(url: String): Headers {
        val host = runCatching { URI(url).host }.getOrNull() ?: ""
        val cookies = savedCookies[host].orEmpty()
        if (cookies.isEmpty()) return Headers.headersOf()
        val cookieStr = cookies.entries.joinToString("; ") { "${it.key}=${it.value}" }
        return mapOf("Cookie" to cookieStr).toHeaders()
    }

    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val cookies = savedCookies[request.url.host]
        if (cookies.isNullOrEmpty()) {
            return chain.proceed(request)
        }
        val cookieStr = cookies.entries.joinToString("; ") { "${it.key}=${it.value}" }
        val updated = request.newBuilder()
            .header("Cookie", cookieStr)
            .build()
        return chain.proceed(updated)
    }
}
