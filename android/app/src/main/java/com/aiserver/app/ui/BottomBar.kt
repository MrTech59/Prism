package com.aiserver.app.ui

import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Chat
import androidx.compose.material.icons.filled.Notifications
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.VerifiedUser
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.setValue

/** Shared unread-alert count so every screen's taskbar shows the badge. */
object BadgeState {
    var unread by mutableIntStateOf(0)
}

/** Navigation callbacks for the four taskbar destinations. */
data class TabActions(
    val chats: () -> Unit,
    val defender: () -> Unit,
    val alerts: () -> Unit,
    val settings: () -> Unit,
)

/** Persistent bottom taskbar shown on all main screens. */
@Composable
fun PrismBottomBar(selected: String, tabs: TabActions) {
    NavigationBar {
        NavigationBarItem(
            selected = selected == "chats",
            onClick = tabs.chats,
            icon = { Icon(Icons.Default.Chat, contentDescription = null) },
            label = { Text("Chats") },
        )
        NavigationBarItem(
            selected = selected == "defender",
            onClick = tabs.defender,
            icon = { Icon(Icons.Default.VerifiedUser, contentDescription = null) },
            label = { Text("Defender") },
        )
        NavigationBarItem(
            selected = selected == "alerts",
            onClick = tabs.alerts,
            icon = {
                BadgedBox(
                    badge = {
                        if (BadgeState.unread > 0) Badge { Text("${BadgeState.unread}") }
                    },
                ) {
                    Icon(Icons.Default.Notifications, contentDescription = null)
                }
            },
            label = { Text("Alerts") },
        )
        NavigationBarItem(
            selected = selected == "settings",
            onClick = tabs.settings,
            icon = { Icon(Icons.Default.Settings, contentDescription = null) },
            label = { Text("Settings") },
        )
    }
}
