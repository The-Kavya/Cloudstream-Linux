package com.lagradost.cloudstream3

import android.app.Activity
import android.content.Context
import java.util.concurrent.ConcurrentHashMap

object CommonActivity {
    fun getActivity(): Activity? = null

    fun showToast(message: String?, duration: Int = 0) {
        System.err.println("[Toast] $message")
    }
}

class CloudStreamApp {
    companion object {
        val context: Context = Context()
        val kv = ConcurrentHashMap<String, Any?>()

        @JvmStatic
        fun <T> setKey(path: String, value: T) {
            if (value == null) kv.remove(path) else kv[path] = value
        }

        @JvmStatic
        fun <T> setKey(folder: String, path: String, value: T) {
            setKey("$folder/$path", value)
        }

        @JvmStatic
        @Suppress("UNCHECKED_CAST")
        fun <T> getKey(path: String): T? = kv[path] as? T

        @JvmStatic
        inline fun <reified T : Any> getKey(path: String, defVal: T?): T? {
            return (kv[path] as? T) ?: defVal
        }

        @JvmStatic
        fun removeKey(path: String) {
            kv.remove(path)
        }

        @JvmStatic
        fun removeKeys(folder: String): Int {
            val prefix = folder.trimEnd('/') + "/"
            val keys = kv.keys.filter { it.startsWith(prefix) }
            keys.forEach { kv.remove(it) }
            return keys.size
        }

        @JvmStatic
        @Suppress("UNCHECKED_CAST")
        fun <T : Any> getKeyClass(path: String, valueType: Class<T>): T? {
            val v = kv[path] ?: return null
            return if (valueType.isInstance(v)) v as T else null
        }

        @JvmStatic
        fun <T : Any> setKeyClass(path: String, value: T) {
            kv[path] = value
        }
    }
}
