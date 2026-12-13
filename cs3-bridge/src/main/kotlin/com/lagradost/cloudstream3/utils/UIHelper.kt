package com.lagradost.cloudstream3.utils

import android.app.Activity
import android.content.Context
import android.view.View
import kotlin.math.roundToInt

object UIHelper {
    val Int.toPx: Int get() = this
    val Int.toDp: Int get() = this
    val Float.toPx: Float get() = this
    val Float.toDp: Float get() = this

    fun Context?.checkWrite(): Boolean = true
    fun Activity?.requestRW() {}
    fun Context?.getSpanCount(): Int = 3
    fun hideKeyboard(view: View?) {}
    fun dismissSafe(dialog: Any?) {}
    fun Context.colorFromAttribute(attr: Int): Int = 0
    fun View.setPadding(all: Int) {}
    fun Int.toRounded(): Int = this.toFloat().roundToInt()
}
