#!/usr/bin/env bash
# Set up a local NeMo-Speech.cpp endpoint for rabblefish.
#
# Downloads the NeMo-Speech.cpp release binary, the Nemotron ASR and
# diarization models, converts Riva-Translate to GGUF, writes an env file and
# prints the `nemo-speech serve` command. Each step skips work that is already
# present and verified, so you can run the script again safely.
#
# See docs/endpoint.md.

set -euo pipefail
# Disable Bash 5.2+ '&' replacement expansion in ${var//pat/rep}.
shopt -u patsub_replacement 2>/dev/null || true

readonly NEMO_VERSION="0.3.0"
readonly NEMO_REPO="https://github.com/NVIDIA/NeMo-Speech.cpp"
readonly HF="https://huggingface.co"
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
readonly script_dir

readonly ASR_REPO="nvidia/nemotron-3.5-asr-streaming-0.6b"
readonly ASR_FILE="nemotron-3.5-asr-streaming-0.6b.q8_0.gguf"
readonly ASR_CONVERTED_FILE="nemotron-3.5-asr-streaming-0.6b.v${NEMO_VERSION}.q8_0.gguf"
readonly DIAR_REPO="nvidia/Nemotron-3-Diarization"
readonly DIAR_FILE="Nemotron-3-Diarization.q8_0.gguf"
readonly NMT_REPO="nvidia/Riva-Translate-4B-Instruct-v2"
readonly NMT_FILE="riva-translate-4b-instruct-v2.q8_0.gguf"

# Free space (GiB) needed under the prefix during model conversion.
readonly ASR_CONVERT_FREE_GIB=6
readonly CONVERT_FREE_GIB=17

backend=""
prefix="${XDG_DATA_HOME:-$HOME/.local/share}/rabblefish/endpoint"
translation=1
convert_asr=0
host="127.0.0.1"
port=8080
threads=4
convert_env_ready=0

usage() {
	cat <<EOF
Usage: $(basename "$0") --backend vulkan|cuda|cpu [options]

Set up a local NeMo-Speech.cpp ${NEMO_VERSION} endpoint (ASR, diarization and
translation) for rabblefish. Run it again at any time: it skips
the steps that are already done and verified.

Options:
  --backend B       vulkan, cuda or cpu. Required. Without it, the script
                    shows a suggestion for this machine and stops.
  --prefix DIR      Install directory.
                    Default: \${XDG_DATA_HOME:-~/.local/share}/rabblefish/endpoint
                    (now: ${prefix})
  --no-translation  Do not convert the Riva-Translate model (saves 4.4 GB and
                    the conversion). You can point translation_endpoint_url at a
                    local llama-server instead (e.g. Hy-MT3 1.8B or TranslateGemma).
  --convert-asr     Convert the Nemotron ASR model locally with NeMo-Speech.cpp
                    ${NEMO_VERSION}'s convert_model.py (keeps pointwise convolution
                    weights in F16 to avoid lost speech from the older HF GGUF).
  --host ADDR       Bind address for the printed serve command (default: ${host}).
                    The endpoint has no login: use a non-loopback address only
                    on a network that you trust.
  --port N          Port for the printed serve command (default: ${port}).
  --threads N       Endpoint worker count (default: ${threads}). Use at least the
                    number of Sources that you capture at the same time.
  -h, --help        Show this help.

The script needs curl, tar, sha256sum, git and uv. It stores all files under
the prefix (temporary files too), never in /tmp.
EOF
}

info() { printf '==> %s\n' "$*"; }
skip() { printf '    skip: %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() {
	printf 'error: %s\n' "$*" >&2
	exit 1
}

need_value() {
	[[ $# -ge 2 && -n $2 ]] || die "option $1 needs a value. See --help."
}

while [[ $# -gt 0 ]]; do
	case $1 in
	--backend)
		need_value "$@"
		backend=$2
		shift 2
		;;
	--backend=*)
		backend=${1#*=}
		shift
		;;
	--prefix)
		need_value "$@"
		prefix=$2
		shift 2
		;;
	--prefix=*)
		prefix=${1#*=}
		shift
		;;
	--no-translation)
		translation=0
		shift
		;;
	--convert-asr)
		convert_asr=1
		shift
		;;
	--host)
		need_value "$@"
		host=$2
		shift 2
		;;
	--host=*)
		host=${1#*=}
		shift
		;;
	--port)
		need_value "$@"
		port=$2
		shift 2
		;;
	--port=*)
		port=${1#*=}
		shift
		;;
	--threads)
		need_value "$@"
		threads=$2
		shift 2
		;;
	--threads=*)
		threads=${1#*=}
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		die "unknown option: $1. See --help."
		;;
	esac
done

# ---------------------------------------------------------------------------
# Checks

suggest_backend() {
	local cap
	if command -v nvidia-smi >/dev/null 2>&1; then
		cap=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n 1 || true)
		if [[ -n $cap ]]; then
			if cuda_cap_ok "$cap"; then
				echo "cuda"
			else
				echo "vulkan"
			fi
			return
		fi
	fi
	if command -v vulkaninfo >/dev/null 2>&1 && vulkaninfo --summary 2>/dev/null | grep -q 'PHYSICAL_DEVICE_TYPE_\(DISCRETE\|INTEGRATED\)_GPU'; then
		echo "vulkan"
		return
	fi
	echo "cpu"
}

# True when compute capability $1 (for example "8.6") is 7.5 or higher.
cuda_cap_ok() {
	local major=${1%%.*} minor=${1#*.}
	[[ $major =~ ^[0-9]+$ && $minor =~ ^[0-9]+$ ]] || return 1
	((major * 10 + minor >= 75))
}

if [[ -z $backend ]]; then
	cat >&2 <<EOF
error: give --backend vulkan, cuda or cpu.
Suggestion for this machine: --backend $(suggest_backend)
  cuda    NVIDIA GPU with compute capability 7.5 or higher (Turing or newer)
  vulkan  any GPU with a Vulkan driver (Intel, AMD, older NVIDIA)
  cpu     no GPU (slow; real time is not guaranteed)
EOF
	exit 2
fi
case $backend in
vulkan | cuda | cpu) ;;
*) die "unknown backend '$backend'. Use vulkan, cuda or cpu." ;;
esac
if [[ -z $host || $host == -* || ! $host =~ ^[A-Za-z0-9._:-]+$ ]]; then
	die "--host must be an IP address or hostname: '$host'."
fi
if ! [[ $port =~ ^[0-9]+$ ]] || ((port < 1 || port > 65535)); then
	die "--port must be a number from 1 to 65535."
fi
if ! [[ $threads =~ ^[0-9]+$ ]] || ((threads < 1)); then
	die "--threads must be a positive number."
fi
[[ -n $prefix ]] || die "--prefix must not be empty."
[[ $prefix != *[[:space:]\"\'\$\`\\]* ]] || die "the prefix must not contain spaces or shell quotes: '$prefix'."
[[ $prefix == /* ]] || prefix="$PWD/$prefix"

[[ $(uname -s) == Linux ]] || die "this script supports Linux only."
[[ $(uname -m) == x86_64 ]] || die "this script supports x86_64 only. On $(uname -m), build NeMo-Speech.cpp from source (see docs/endpoint.md)."

missing=()
for tool in curl tar sha256sum git uv; do
	command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
((${#missing[@]} == 0)) || die "install these tools first: ${missing[*]}."

if [[ $backend == cuda ]]; then
	if command -v nvidia-smi >/dev/null 2>&1; then
		while read -r cap; do
			[[ -n $cap ]] || continue
			cuda_cap_ok "$cap" || die "a GPU on this machine has CUDA compute capability $cap. The prebuilt CUDA archive supports 7.5 or higher only. Use --backend vulkan, or build NeMo-Speech.cpp from source for this GPU (see docs/endpoint.md)."
		done < <(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null || true)
	else
		warn "nvidia-smi not found: cannot check the CUDA compute capability (7.5 or higher is necessary)."
	fi
fi

if [[ $host != 127.* && $host != localhost && $host != ::1 ]]; then
	warn "the endpoint will listen on $host. It has no login: anyone who can reach this port can use it."
fi

readonly archive_name="nemo-speech-${NEMO_VERSION}-linux-x86_64-${backend}"
readonly downloads="$prefix/downloads"
readonly models="$prefix/models"
readonly install_dir="$prefix/$archive_name"
readonly bin_link="$prefix/bin/nemo-speech"
readonly env_file="$prefix/endpoint.env"

mkdir -p "$downloads" "$models" "$prefix/bin"

# ---------------------------------------------------------------------------
# Helpers

# Download URL $1 to file $2 with resume. Write to $2.part and move it into
# place only when the download completes.
fetch() {
	local url=$1 out=$2 code=0 http_code=""
	if [[ -f $out.part ]]; then
		http_code=$(curl -fL --retry 3 --retry-delay 5 -C - --progress-bar -w '%{http_code}' -o "$out.part" "$url") || code=$?
		if [[ $http_code == 416 || $code == 33 ]]; then
			# Existing .part may already be complete or larger than remote: restart cleanly.
			rm -f "$out.part"
			curl -fL --retry 3 --retry-delay 5 --progress-bar -o "$out.part" "$url" ||
				die "download failed: $url"
		elif ((code != 0)); then
			die "download failed: $url"
		fi
	else
		curl -fL --retry 3 --retry-delay 5 --progress-bar -o "$out.part" "$url" ||
			die "download failed: $url"
	fi
	mv -f "$out.part" "$out"
}

# True when "$dir/$file.sha256" exists and the file matches it.
sidecar_ok() {
	local dir=$1 file=$2
	[[ -f $dir/$file && -f $dir/$file.sha256 ]] || return 1
	(cd "$dir" && sha256sum --status -c "$file.sha256")
}

# ---------------------------------------------------------------------------
# Step 1: NeMo-Speech.cpp release binary

step_binary() {
	local tarball="$archive_name.tar.gz"
	local url="$NEMO_REPO/releases/download/v$NEMO_VERSION/$tarball"
	info "1/4 NeMo-Speech.cpp $NEMO_VERSION ($backend)"

	if [[ -x $install_dir/bin/nemo-speech ]] && sidecar_ok "$downloads" "$tarball"; then
		skip "$install_dir is present and the archive checksum is correct."
	else
		if sidecar_ok "$downloads" "$tarball"; then
			skip "archive is present and its checksum is correct."
		else
			fetch "$url.sha256" "$downloads/$tarball.sha256"
			fetch "$url" "$downloads/$tarball"
			(cd "$downloads" && sha256sum -c "$tarball.sha256") ||
				die "checksum of $tarball is not correct. Remove $downloads/$tarball and try again."
		fi
		local staging="$prefix/.extract"
		rm -rf "$staging" "$install_dir"
		mkdir -p "$staging"
		tar -xzf "$downloads/$tarball" -C "$staging"
		[[ -x $staging/$archive_name/bin/nemo-speech ]] ||
			die "the archive does not contain $archive_name/bin/nemo-speech."
		mv "$staging/$archive_name" "$install_dir"
		rmdir "$staging"
		echo "    installed $install_dir"
	fi

	local target="../$archive_name/bin/nemo-speech"
	if [[ $(readlink "$bin_link" 2>/dev/null || true) != "$target" ]]; then
		ln -sfn "$target" "$bin_link"
		echo "    linked $bin_link -> $target"
	fi
	"$bin_link" --version >/dev/null 2>&1 ||
		die "$bin_link does not run. Check the $backend driver and libraries (run '$bin_link --version' to see the error)."
}

# ---------------------------------------------------------------------------
# Step 2: ASR and diarization models from Hugging Face

# Print "<sha256> <size>" for file $2 in repo $1 from the Hugging Face tree
# API. The sha256 is "-" when the API gives no LFS oid. Print nothing on
# failure.
hf_file_info() {
	local repo=$1 file=$2 json info size
	json=$(curl -fsSL "$HF/api/models/$repo/tree/main" 2>/dev/null) || return 0
	if command -v python3 >/dev/null 2>&1; then
		info=$(
			python3 -c '
import json, re, sys
target = sys.argv[1]
data = json.load(sys.stdin)
if isinstance(data, list):
    for item in data:
        if isinstance(item, dict) and item.get("path") == target:
            lfs = item.get("lfs") if isinstance(item.get("lfs"), dict) else {}
            oid = lfs.get("oid")
            size = lfs.get("size") if lfs.get("size") is not None else item.get("size")
            if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                valid_oid = isinstance(oid, str) and bool(re.fullmatch(r"[0-9a-fA-F]{64}", oid))
                print(oid.lower() if valid_oid else "-", size)
            break
' "$file" <<<"$json" 2>/dev/null || true
		)
		if [[ -n $info ]]; then
			printf '%s\n' "$info"
			return 0
		fi
	elif command -v jq >/dev/null 2>&1; then
		info=$(
			jq -r --arg f "$file" '
				if type == "array" then .[] else empty end |
				select(type == "object" and .path == $f) |
				(.lfs.size // .size) as $sz |
				select(($sz | type) == "number" and $sz >= 0) |
				(if (.lfs.oid | type) == "string" and (.lfs.oid | test("^[0-9a-fA-F]{64}$"))
				 then (.lfs.oid | ascii_downcase) else "-" end) + " " + ($sz | floor | tostring)
			' <<<"$json" 2>/dev/null | head -n 1 || true
		)
		if [[ -n $info ]]; then
			printf '%s\n' "$info"
			return 0
		fi
	fi
	# No LFS oid or JSON parser unavailable: use the size from the download headers.
	size=$(curl -fsSIL "$HF/$repo/resolve/main/$file" 2>/dev/null |
		tr -d '\r' | sed -n 's/^x-linked-size: *//Ip' | tail -n 1 || true)
	[[ -n $size ]] && printf -- '- %s\n' "$size"
	return 0
}

fetch_model() {
	local repo=$1 file=$2 info_line sha size actual
	if sidecar_ok "$models" "$file"; then
		skip "$file is present and verified."
		return
	fi
	info_line=$(hf_file_info "$repo" "$file")
	[[ -n $info_line ]] || die "cannot get the size of $repo/$file from Hugging Face."
	read -r sha size <<<"$info_line"
	echo "    download $repo/$file ($((size / 1024 / 1024)) MiB)"
	fetch "$HF/$repo/resolve/main/$file" "$models/$file"
	actual=$(stat -c %s "$models/$file")
	[[ $actual == "$size" ]] || {
		rm -f "$models/$file"
		die "$file has $actual bytes, expected $size. Run the script again."
	}
	if [[ $sha == - ]]; then
		warn "Hugging Face gives no sha256 for $file: only its size is verified."
		sha=$(sha256sum "$models/$file" | cut -d' ' -f1)
	fi
	printf '%s  %s\n' "$sha" "$file" >"$models/$file.sha256"
	(cd "$models" && sha256sum -c "$file.sha256") || {
		rm -f "$models/$file" "$models/$file.sha256"
		die "checksum of $file is not correct. Run the script again."
	}
}

ensure_convert_env() {
	local min_free_gib=$1
	local work="$prefix/work/convert"
	local src="$work/src" venv="$work/venv"
	mkdir -p "$work/tmp"

	local free_kib free_gib
	free_kib=$(df --output=avail -k "$work" 2>/dev/null | awk 'NR == 2 { print $1 }' || true)
	[[ $free_kib =~ ^[0-9]+$ ]] || free_kib=$(df -Pk "$work" | awk 'NR == 2 { print $(NF-2) }')
	free_gib=$((free_kib / 1024 / 1024))
	((free_gib >= min_free_gib)) ||
		die "the conversion needs about $min_free_gib GiB free under $prefix, but only $free_gib GiB is free. Free some space, or skip the conversion."

	if ((convert_env_ready)); then
		return
	fi

	# Keep all temporary and cache files in the work directory, so that the
	# cleanup removes them. Read an existing Hugging Face token before HF_HOME
	# changes.
	local token_file="${HF_HOME:-$HOME/.cache/huggingface}/token"
	if [[ -z ${HF_TOKEN:-} && -r $token_file ]]; then
		HF_TOKEN=$(<"$token_file")
		export HF_TOKEN
	fi
	export HF_HOME="$work/hf" TMPDIR="$work/tmp" UV_CACHE_DIR="$work/uv-cache"

	# A failed conversion leaves its work files. Do not use them with another
	# NeMo-Speech.cpp version. The downloaded checkpoint in $HF_HOME stays valid.
	if [[ -f $src/VERSION && $(<"$src/VERSION") != *" $NEMO_VERSION" ]]; then
		echo "    remove the conversion source and venv of another version"
		rm -rf "$src" "$venv"
	fi
	if [[ ! -f $src/convert_model.py ]]; then
		echo "    clone NeMo-Speech.cpp v$NEMO_VERSION source"
		rm -rf "$src"
		git -c advice.detachedHead=false clone --quiet --depth 1 --branch "v$NEMO_VERSION" "$NEMO_REPO.git" "$src"
	fi
	if [[ ! -f $src/llama.cpp/convert_hf_to_gguf.py ]]; then
		echo "    fetch the pinned llama.cpp submodule"
		git -C "$src" submodule update --init --depth 1 llama.cpp
	fi

	if [[ ! -f $venv/.rabblefish-ready ]]; then
		echo "    create the conversion venv (CPU PyTorch)"
		rm -rf "$venv"
		uv venv --quiet -p 3.12 "$venv"
		uv pip install --quiet --python "$venv/bin/python" \
			-r "$src/requirements.txt" --index-strategy unsafe-best-match
		touch "$venv/.rabblefish-ready"
	fi
	convert_env_ready=1
}

convert_hf_model() {
	local repo=$1 file=$2 min_free_gib=$3 note=$4
	local work="$prefix/work/convert"
	local src="$work/src" venv="$work/venv" part="$models/${file%.gguf}.part.gguf"
	ensure_convert_env "$min_free_gib"
	echo "    convert $repo ($note)"
	rm -f "$part"
	"$venv/bin/python" "$src/convert_model.py" "$repo" \
		--outfile "$part" --outtype q8_0 --cache-dir "$HF_HOME/hub" ||
		die "the conversion failed. The work files stay in $work, so a new run continues the download. Remove that directory to start again."
	[[ $(head -c 4 "$part") == GGUF ]] || die "$part is not a GGUF file."

	mv -f "$part" "$models/$file"
	(cd "$models" && sha256sum "$file" >"$file.sha256")
	echo "    wrote $models/$file"
}

cleanup_convert_env() {
	local work="$prefix/work/convert"
	if ((convert_env_ready)); then
		echo "    remove the work files ($work)"
		rm -rf "$work"
		rmdir "$prefix/work" 2>/dev/null || true
		convert_env_ready=0
	fi
}

step_models() {
	info "2/4 ASR and diarization models"
	if ((convert_asr)); then
		if sidecar_ok "$models" "$ASR_CONVERTED_FILE"; then
			skip "$ASR_CONVERTED_FILE is present and verified."
		else
			convert_hf_model "$ASR_REPO" "$ASR_CONVERTED_FILE" "$ASR_CONVERT_FREE_GIB" \
				"keeps pointwise conv weights in F16; downloads ~1.2 GB"
		fi
	else
		fetch_model "$ASR_REPO" "$ASR_FILE"
	fi
	fetch_model "$DIAR_REPO" "$DIAR_FILE"
}

# ---------------------------------------------------------------------------
# Step 3: convert Riva-Translate to GGUF

step_translation() {
	info "3/4 translation model ($NMT_REPO)"
	if ((!translation)); then
		skip "--no-translation is set."
		cleanup_convert_env
		return
	fi
	if sidecar_ok "$models" "$NMT_FILE"; then
		skip "$NMT_FILE is present and verified."
		cleanup_convert_env
		return
	fi
	convert_hf_model "$NMT_REPO" "$NMT_FILE" "$CONVERT_FREE_GIB" \
		"downloads about 9 GB the first time"
	cleanup_convert_env
}

# ---------------------------------------------------------------------------
# Step 4: env file, systemd unit and serve command

# Update an installed endpoint unit from the template, because the unit holds
# the server flags. Do not install a unit when there is none, and do not restart
# one: the running endpoint can be in use.
update_systemd_unit() {
	local unit_name=rabblefish-endpoint.service
	local unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$unit_name"
	local template="$script_dir/systemd/$unit_name"
	local default_prefix='%h/.local/share/rabblefish/endpoint'
	if [[ ! -f $unit ]]; then
		skip "no installed $unit_name to update."
		return
	fi
	if [[ ! -f $template ]]; then
		warn "$template is missing: cannot update $unit."
		return
	fi

	# Another prefix owns the unit when its EnvironmentFile is not ours.
	local unit_env
	unit_env=$(sed -n 's/^EnvironmentFile=-\{0,1\}//p' "$unit" | head -n 1)
	unit_env=${unit_env//%h/$HOME}
	if [[ $unit_env != "$env_file" ]]; then
		warn "$unit reads $unit_env, not $env_file: the script does not change it."
		return
	fi

	local new unit_prefix=$default_prefix
	[[ $prefix == "$HOME/.local/share/rabblefish/endpoint" ]] || unit_prefix=$prefix
	new=$(<"$template")
	new=${new//"$default_prefix"/$unit_prefix}
	if [[ $(<"$unit") == "$new" ]]; then
		skip "$unit is up to date."
		return
	fi

	cp -p "$unit" "$unit.bak"
	printf '%s\n' "$new" >"$unit.new"
	mv -f "$unit.new" "$unit"
	echo "    updated $unit (the old file is $unit.bak)"
	if ! command -v systemctl >/dev/null 2>&1 || ! systemctl --user daemon-reload; then
		warn "cannot reload systemd: run 'systemctl --user daemon-reload'."
		return
	fi
	if systemctl --user is-active --quiet "$unit_name"; then
		echo "    the running endpoint keeps its old flags until you run: systemctl --user restart $unit_name"
	fi
}

step_env() {
	info "4/4 env file, systemd unit and serve command"
	local asr_file="$ASR_FILE"
	if ((convert_asr)); then
		asr_file="$ASR_CONVERTED_FILE"
	elif [[ -f $models/$ASR_CONVERTED_FILE ]]; then
		warn "$ASR_CONVERTED_FILE exists, but --convert-asr was not passed: using $ASR_FILE."
	fi
	local nmt_model="" nmt_args=""
	if ((translation)); then
		nmt_model="$models/$NMT_FILE"
		nmt_args="--nmt.model.path $nmt_model"
	elif [[ -f $models/$NMT_FILE ]]; then
		warn "--no-translation is set: the endpoint will not load $models/$NMT_FILE."
	fi

	local new
	new=$(
		cat <<EOF
# Written by scripts/setup-endpoint.sh. Run the script again to change it.
# Read by scripts/systemd/rabblefish-endpoint.service (EnvironmentFile=) and by sh.
NEMO_SPEECH_BIN="$bin_link"
RABBLEFISH_ENDPOINT_ASR_MODEL="$models/$asr_file"
RABBLEFISH_ENDPOINT_DIAR_MODEL="$models/$DIAR_FILE"
RABBLEFISH_ENDPOINT_NMT_MODEL="$nmt_model"
RABBLEFISH_ENDPOINT_NMT_ARGS="$nmt_args"
RABBLEFISH_ENDPOINT_DEVICE="$backend"
RABBLEFISH_ENDPOINT_HOST="$host"
RABBLEFISH_ENDPOINT_PORT="$port"
RABBLEFISH_ENDPOINT_THREADS="$threads"
EOF
	)
	if [[ -f $env_file && $(<"$env_file") == "$new" ]]; then
		skip "$env_file is up to date."
	else
		printf '%s\n' "$new" >"$env_file"
		echo "    wrote $env_file"
	fi
	update_systemd_unit

	local cmd=("$bin_link" serve
		--asr-model "$models/$asr_file"
		--diar-model "$models/$DIAR_FILE")
	((translation)) && cmd+=(--nmt.model.path "$models/$NMT_FILE")
	cmd+=(--device "$backend" --host "$host" --port "$port" --no-ui
		--threads "$threads"
		--asr.endpointing.enable=true --asr.batching.enabled=false
		--asr.streaming.rnnt_right_context=6)

	local url_host=$host
	[[ $host == 0.0.0.0 || $host == :: ]] && url_host="<this machine's address>"
	[[ $url_host == *:* && $url_host != \<* ]] && url_host="[$url_host]"

	cat <<EOF

Done. Start the endpoint with:

  $(printf '%q ' "${cmd[@]}" | sed 's/ $//; s/ --/ \\\n    --/g')

Or copy scripts/systemd/rabblefish-endpoint.service to ~/.config/systemd/user/ and
run (see docs/endpoint.md):

  systemctl --user enable --now rabblefish-endpoint.service

Point the app at the endpoint:

  export RABBLEFISH_ASR_ENDPOINT_URL=ws://$url_host:$port

or in ~/.config/rabblefish/config.toml:

  asr_endpoint_url = "ws://$url_host:$port"

Check it with: curl http://$url_host:$port/ready
EOF
}

info "prefix: $prefix"
step_binary
step_models
step_translation
step_env
