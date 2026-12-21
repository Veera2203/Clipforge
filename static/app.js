let videoId = null;
let mode = "auto";
const $ = id => document.getElementById(id);

function status(message) {
    $("status").textContent = message;
}

function setSource(data) {
    videoId = data.video_id;
    $("sourceInfo").classList.remove("hidden");
    $("sourceInfo").textContent =
        `✓ ${data.filename} · ${(data.duration / 60).toFixed(1)} min`;
    $("createBtn").disabled = false;
    status("Source ready. Choose your clip settings.");
}

// Source tabs
$("uploadTab").onclick = () => {
    $("uploadTab").classList.add("active");
    $("youtubeTab").classList.remove("active");
    $("uploadBox").classList.remove("hidden");
    $("youtubeBox").classList.add("hidden");
};
$("youtubeTab").onclick = () => {
    $("youtubeTab").classList.add("active");
    $("uploadTab").classList.remove("active");
    $("youtubeBox").classList.remove("hidden");
    $("uploadBox").classList.add("hidden");
};

// Upload video
$("file").onchange = async event => {
    const file = event.target.files[0];
    if (!file) return;
    status("Uploading video...");
    const form = new FormData();
    form.append("video", file);
    try {
        const response = await fetch("/api/upload", { method: "POST", body: form });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Upload failed.");
        setSource(data);
    } catch (error) {
        status("Error: " + error.message);
    }
};

// YouTube import
$("ytBtn").onclick = async () => {
    const form = new FormData();
    form.append("url", $("yturl").value.trim());
    status("Importing YouTube video...");
    try {
        const response = await fetch("/api/youtube", { method: "POST", body: form });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "YouTube import failed.");
        setSource(data);
    } catch (error) {
        status("Error: " + error.message);
    }
};

// Clipping mode
document.querySelectorAll(".mode").forEach(button => {
    button.onclick = () => {
        mode = button.dataset.mode;
        document.querySelectorAll(".mode").forEach(item => {
            item.classList.toggle("selected", item === button);
            item.querySelector(".choice-dot").classList.toggle("checked", item === button);
        });
        $("manualBox").classList.toggle("hidden", mode !== "manual");
    };
});

// Duration presets
document.querySelectorAll("[data-duration]").forEach(button => {
    button.onclick = () => {
        document.querySelectorAll("[data-duration]").forEach(item => item.classList.toggle("selected", item === button));
        const custom = button.dataset.duration === "custom";
        $("clipDuration").classList.toggle("hidden", !custom);
        if (!custom) $("clipDuration").value = button.dataset.duration;
        else $("clipDuration").focus();
    };
});

// Manual timestamps
function addRange() {
    const element = document.createElement("div");
    element.className = "range";
    element.innerHTML = `
        <input class="start" placeholder="Start (e.g. 00:01:20)">
        <input class="end" placeholder="End (e.g. 00:02:00)">
        <button class="remove" type="button" title="Remove">×</button>
    `;
    element.querySelector(".remove").onclick = () => element.remove();
    $("ranges").appendChild(element);
}
$("addRange").onclick = addRange;
document.querySelectorAll(".range .remove").forEach(button => {
    button.onclick = () => button.closest(".range").remove();
});

function seconds(value) {
    if (!value.includes(":")) return Number(value);
    return value.split(":").reduce((total, part) => total * 60 + Number(part), 0);
}

// Create clips
$("createBtn").onclick = async () => {
    if (!videoId) return;
    let timestamps = [];
    if (mode === "manual") {
        timestamps = [...document.querySelectorAll(".range")].map(element => ({
            start: seconds(element.querySelector(".start").value.trim()),
            end: seconds(element.querySelector(".end").value.trim())
        })).filter(item =>
            Number.isFinite(item.start) && Number.isFinite(item.end) && item.end > item.start
        );
        if (!timestamps.length) {
            status("Please enter at least one valid start and end time.");
            return;
        }
    }

    const aspectRatio = $("aspectRatio").value;
    const subtitles = $("subtitleToggle").checked;
    $("createBtn").disabled = true;
    status(mode === "auto"
        ? "Detecting scenes across the entire video and creating clips. This may take time..."
        : "Creating your clips. Please wait...");

    try {
        const response = await fetch("/api/clips", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                video_id: videoId,
                mode,
                duration: Number($("clipDuration").value),
                timestamps,
                aspect_ratio: aspectRatio,
                subtitles
            })
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Clip generation failed.");
        $("results").classList.remove("hidden");
        $("clipList").innerHTML = data.clips.map(clip => `
            <div class="clip">
                <b>${clip.name}</b>
                <small>${clip.start}s – ${clip.end}s · ${clip.aspect_ratio}</small>
                <a href="${clip.url}" download>↓ Download MP4</a>
            </div>
        `).join("");
        status(data.message);
        $("results").scrollIntoView({ behavior: "smooth" });
    } catch (error) {
        status("Error: " + error.message);
    } finally {
        $("createBtn").disabled = !videoId;
    }a
};
