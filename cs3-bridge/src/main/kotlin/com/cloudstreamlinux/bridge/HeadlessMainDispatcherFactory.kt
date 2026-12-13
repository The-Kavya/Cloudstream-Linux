package com.cloudstreamlinux.bridge

import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.InternalCoroutinesApi
import kotlinx.coroutines.MainCoroutineDispatcher
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.internal.MainDispatcherFactory
import java.util.concurrent.Executors
import kotlin.coroutines.CoroutineContext

@OptIn(InternalCoroutinesApi::class)
class HeadlessMainDispatcher(
    private val delegate: CoroutineDispatcher,
    private val isImmediate: Boolean = false
) : MainCoroutineDispatcher() {
    override val immediate: MainCoroutineDispatcher
        get() = if (isImmediate) this else HeadlessMainDispatcher(delegate, true)

    override fun isDispatchNeeded(context: CoroutineContext): Boolean = !isImmediate

    override fun dispatch(context: CoroutineContext, block: Runnable) {
        delegate.dispatch(context, block)
    }
}

@OptIn(InternalCoroutinesApi::class)
class HeadlessMainDispatcherFactory : MainDispatcherFactory {
    override val loadPriority: Int
        get() = 10

    override fun createDispatcher(allFactories: List<MainDispatcherFactory>): MainCoroutineDispatcher {
        val exec = Executors.newSingleThreadExecutor { r ->
            Thread(r, "cs3-main-dispatcher").apply { isDaemon = true }
        }
        return HeadlessMainDispatcher(exec.asCoroutineDispatcher())
    }
}
