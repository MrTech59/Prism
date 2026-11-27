package com.aiserver.app.ui

import android.widget.TextView
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import io.noties.markwon.Markwon

@Composable
fun MarkdownText(text: String, modifier: Modifier = Modifier) {
    val context = LocalContext.current
    val markwon = androidx.compose.runtime.remember {
        Markwon.create(context)
    }
    AndroidView(
        modifier = modifier,
        factory = { ctx ->
            TextView(ctx).apply {
                textSize = 15f
                setTextColor(android.graphics.Color.parseColor("#ECECEC"))
                setLineSpacing(0f, 1.3f)
            }
        },
        update = { tv -> markwon.setMarkdown(tv, text) },
    )
}
