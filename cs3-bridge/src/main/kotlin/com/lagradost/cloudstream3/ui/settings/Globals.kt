package com.lagradost.cloudstream3.ui.settings

import android.content.Context

object Globals {
    var beneneCount = 0

    const val PHONE: Int = 0b00001
    const val TV: Int = 0b00010
    const val EMULATOR: Int = 0b00100
    private var layoutId = PHONE

    fun Context.updateTv() {
        layoutId = PHONE
    }

    fun isLandscape(): Boolean = true

    fun isLayout(flags: Int): Boolean = (layoutId and flags) != 0
}
