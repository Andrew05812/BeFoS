package app.befos.core.network

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Whether this device currently has a network to send anything on.
 *
 * Deliberately about the *network* and not about the backend. A phone on hotel Wi-Fi with a
 * captive portal, a VPN that blackholes packets and a firewall that drops one route all report a
 * live default network while every request to the server fails — so treating "connected" as
 * "reachable" would put the app in its Online state exactly when nothing works. What answers that
 * question is the result of a real request, which is why [app.befos.data.offline.Outbox] decides
 * between retrying and giving up from the transport's own answer rather than from this flow.
 *
 * What this flow is for is the other half of the picture: it is the only signal that can say
 * *early* that nothing is going to leave the device, so the composer can stop promising an
 * answer it cannot get and the queue can stop burning attempts on a radio that is off.
 *
 * One callback for the whole process, registered lazily: the state is a fact about the device
 * rather than about a screen, and a monitor per screen would be N callbacks racing to describe
 * the same link.
 */
class NetworkMonitor(context: Context) {

    private val connectivity: ConnectivityManager? =
        context.applicationContext.getSystemService(ConnectivityManager::class.java)

    private val _online = MutableStateFlow(readThrough())
    val online: StateFlow<Boolean> = _online.asStateFlow()

    /**
     * When the link came back the last time it came back, 0 while it has never been down.
     *
     * The only evidence a screen has that «the connection is being restored» is a claim it can
     * check: comparing this against the moment the server last answered tells the difference
     * between a radio that just re-associated and a backend that has actually spoken since. Without
     * it the words would be decoration over a guess.
     */
    private val _cameBackAtMs = MutableStateFlow(0L)
    val cameBackAtMs: StateFlow<Long> = _cameBackAtMs.asStateFlow()

    private val callback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            markOnline()
        }

        override fun onLost(network: Network) {
            // Re-read rather than assuming this was the last one: a phone with Wi-Fi and cellular
            // loses one of them while the other still carries traffic, and an `onLost` that answered
            // unconditionally would put the app in its offline dress for a handover nobody feels.
            _online.value = readThrough()
        }
    }

    private fun markOnline() {
        if (!_online.value) _cameBackAtMs.value = System.currentTimeMillis()
        _online.value = true
    }

    /** Register for changes. Idempotent, and safe to call from wherever the app is wired up. */
    fun start() {
        connectivity?.registerDefaultNetworkCallback(callback)
    }

    fun stop() {
        try {
            connectivity?.unregisterNetworkCallback(callback)
        } catch (_: IllegalArgumentException) {
            // Already unregistered — the process is tearing down and there is nothing to undo.
        }
    }

    private fun readThrough(): Boolean {
        val manager = connectivity ?: return false
        val network = manager.activeNetwork ?: return false
        val capabilities = manager.getNetworkCapabilities(network) ?: return false
        return capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }
}
