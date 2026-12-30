#!/usr/bin/env bash

# Prepare this machine for the demos, run every demo that can run in the
# current environment, and report every problem together at the end.

set -u
set -o pipefail

script_path="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
checker="$repo_root/.github/scripts/check_results.py"
pumba_nettools_image="ghcr.io/alexei-led/pumba-alpine-nettools:latest@sha256:bdcfacdd0c42f64cd280319d6dd5d3911f33425ce4a5168bb1b7de9570b72cd1"
fix_with_codex=false
allow_codex_prompt=true
offline=false
use_nvm=false
use_sdkman=false
codex_bin=""
original_path="$PATH"
original_docker_host="${DOCKER_HOST-}"
original_docker_context="${DOCKER_CONTEXT-}"
original_socket_override="${TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE-}"
original_java_home="${JAVA_HOME-}"
prepared_report_dir=""
temp_parent=""
temp_root=""
diagnostic_root=""
diagnostic_parent=""
preflight_log=""
codex_log=""
interactive_terminal=false
terminal_state=""
last_reason=""
passed=()
failed=()
setup_problems=()
not_checked=()
root_demos=(
    artillery
    jest-fail-on-console
    jest-msw
    jest-parameterized
    junit-assertj
    junit-awaitility
    junit-datafaker
    junit-instancio
    junit-mockito
    junit-mockserver
    junit-parameterized
    junit-pioneer
    junit-testcontainers-toxiproxy
    pumba
    webdriverio
)

usage() {
    printf '%s\n' \
        'Usage: .github/scripts/check_all_demos.sh [--fix-with-codex] [--no-codex]' \
        '' \
        'Prepares and checks every presentation demo. Set' \
        'TESTING_TOOLBOX_OFFLINE=true to verify the cached offline state.' \
        '' \
        '  --fix-with-codex  Run Codex non-interactively with --yolo after a failure' \
        '  --no-codex       Never prompt or invoke Codex (intended for agents)' \
        '  --help           Show this help'
}

original_args=("$@")
while [[ $# -gt 0 ]]; do
    case "$1" in
        --fix-with-codex) fix_with_codex=true ;;
        --no-codex) allow_codex_prompt=false ;;
        --help|-h) usage; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done
# --no-codex wins even when both flags are supplied.
[[ "$allow_codex_prompt" == false ]] && fix_with_codex=false

save_diagnostics() {
    if [[ -n "$temp_root" && -d "$temp_root" && -n "$diagnostic_root" && -d "$diagnostic_root" ]]; then
        mkdir -p "$diagnostic_root/checks"
        cp -R "$temp_root/." "$diagnostic_root/checks/" 2>/dev/null || true
    fi
}

cleanup() {
    [[ -n "$temp_parent" && -n "$temp_root" && -d "$temp_root" ]] || return
    [[ "$(dirname "$temp_root")" == "$temp_parent" ]] || return
    save_diagnostics
    case "$(basename "$temp_root")" in
        testing-toolbox.??????) rm -rf -- "$temp_root" ;;
    esac
}
trap cleanup EXIT

section() {
    printf '\n== %s ==\n' "$1"
}

reason() {
    last_reason="$1"
    printf 'Problem: %s\n' "$last_reason" >&2
    return 1
}

record() {
    local label="$1"
    shift
    last_reason=""
    section "$label"
    if "$@"; then
        passed+=("$label")
    else
        failed+=("$label${last_reason:+: $last_reason}")
    fi
}

setup_problem() {
    setup_problems+=("$1")
    printf 'Setup problem: %s\n' "$1" >&2
}

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

is_registered_root_demo() {
    local candidate="$1" demo
    for demo in "${root_demos[@]}"; do
        [[ "$candidate" == "$demo" ]] && return 0
    done
    return 1
}

check_root_layout() {
    local path demo
    for path in "$repo_root"/*/; do
        demo="$(basename "$path")"
        if ! is_registered_root_demo "$demo"; then
            reason "visible root directory '$demo' is not registered as a runnable demo"
            return
        fi
        if [[ ! -f "$path/README.md" ]]; then
            reason "visible root demo '$demo' has no README.md with its run instructions"
            return
        fi
    done
    for demo in "${root_demos[@]}"; do
        if [[ ! -d "$repo_root/$demo" ]]; then
            reason "registered root demo '$demo' is missing"
            return
        fi
    done
    return 0
}

is_online() {
    if [[ "${TESTING_TOOLBOX_OFFLINE:-false}" == "true" ]]; then
        return 1
    fi
    curl --head --silent --fail --max-time 8 https://registry.npmjs.org/ >/dev/null 2>&1
}

internet_is_reachable() {
    curl --head --silent --fail --max-time 8 https://registry.npmjs.org/ >/dev/null 2>&1
}

expected_java_major() {
    awk '$1 == "java" {sub(/^temurin-/, "", $2); print $2}' "$repo_root/.tool-versions"
}

expected_node_major() {
    awk '$1 == "nodejs" {print $2}' "$repo_root/.tool-versions"
}

java_is_expected_temurin() {
    command_exists java || return 1
    local java_expected java_output
    java_expected="$(expected_java_major)"
    java_output="$(java -XshowSettings:properties -version 2>&1)" || return 1
    printf '%s\n' "$java_output" | grep -Eq "java[.]version = ${java_expected}([.]|$)" &&
        printf '%s\n' "$java_output" | grep -Eqi 'Eclipse Adoptium|Temurin'
}

node_is_expected_major() {
    command_exists node || return 1
    [[ "$(node --version | sed 's/^v//; s/[.].*$//')" == "$(expected_node_major)" ]]
}

bootstrap_nvm() {
    if ! command_exists nvm; then
        local nvm_dir="${NVM_DIR:-${HOME}/.nvm}"
        local nvm_script="" candidate
        for candidate in "$nvm_dir/nvm.sh" /opt/homebrew/opt/nvm/nvm.sh /usr/local/opt/nvm/nvm.sh; do
            if [[ -s "$candidate" ]]; then
                nvm_script="$candidate"
                break
            fi
        done
        if [[ -n "$nvm_script" ]]; then
            # nvm is a shell function, so scripts must load it explicitly.
            NVM_DIR="$nvm_dir"
            export NVM_DIR
            # shellcheck source=/dev/null
            . "$nvm_script"
        fi
    fi
    command_exists nvm || return
    use_nvm=true

    local node_expected
    node_expected="$(expected_node_major)"
    section "Install pinned Node.js with nvm"
    if [[ "$offline" == true ]]; then
        if ! nvm use "$node_expected"; then
            setup_problem "nvm does not have Node.js $node_expected cached"
            return
        fi
    elif ! nvm install "$node_expected"; then
        setup_problem "nvm could not install Node.js $node_expected"
        return
    fi
    # nvm replaces an existing PATH entry in place. Put its selected bin first
    # so Homebrew cannot shadow Node, npm, or pnpm in a fresh offline shell.
    if [[ -n "${NVM_BIN:-}" ]]; then
        export PATH="$NVM_BIN:$PATH"
        hash -r
    fi
    if ! node_is_expected_major; then
        setup_problem "nvm did not activate Node.js $node_expected"
        return
    fi
}

bootstrap_pnpm() {
    local expected prefix candidate pnpm_home pnpm_bin
    if ! command_exists node; then
        setup_problem "node is unavailable, so the pinned pnpm version cannot be selected"
        return
    fi
    expected="$(node -e 'const fs = require("fs"); const pkg = JSON.parse(fs.readFileSync(process.argv[1], "utf8")); const version = String(pkg.packageManager || "").split("@")[1] || ""; if (!version) process.exit(1); process.stdout.write(version);' "$repo_root/webdriverio/package.json" 2>/dev/null || true)"
    if [[ -z "$expected" ]]; then
        setup_problem "the pinned pnpm version could not be read from webdriverio/package.json"
        return
    fi
    # nvm can leave Homebrew ahead of its existing bin entry in PATH. Select
    # the CLI installed beside Node before considering an older global launcher.
    prefix="$(npm prefix --global 2>/dev/null || true)"
    if [[ -n "${PNPM_HOME:-}" ]]; then
        pnpm_home="$PNPM_HOME"
    elif [[ "$(uname -s)" == Darwin ]]; then
        pnpm_home="$HOME/Library/pnpm"
    else
        pnpm_home="${XDG_DATA_HOME:-$HOME/.local/share}/pnpm"
    fi
    for candidate in "$prefix/bin/pnpm" "$pnpm_home/bin/pnpm" "$pnpm_home/pnpm"; do
        if [[ -n "$prefix" || "$candidate" != "$prefix/bin/pnpm" ]] &&
            [[ -x "$candidate" && "$("$candidate" --version 2>/dev/null)" == "$expected" ]]; then
            pnpm_bin="$(dirname "$candidate")"
            export PATH="$pnpm_bin:$PATH"
            hash -r
            break
        fi
    done
    if command_exists pnpm && [[ "$(pnpm --version)" == "$expected" ]]; then
        printf 'Using pnpm %s: %s\n' "$expected" "$(command -v pnpm)"
        return
    fi
    # Older pnpm launchers install pnpm 12 without its native install script and
    # then spawn its shebang-less fallback directly, which fails with ENOEXEC on
    # macOS. Install the pinned CLI normally, allowing its native binary installer.
    if [[ "$offline" == true ]]; then
        setup_problem "pnpm $expected is not active; reconnect to install the pinned CLI"
        return
    fi
    section "Install pinned pnpm"
    if ! npm install --global "pnpm@$expected" --allow-scripts=pnpm; then
        setup_problem "npm could not install pnpm $expected"
        return
    fi
    prefix="$(npm prefix --global 2>/dev/null || true)"
    if [[ -n "$prefix" ]]; then
        pnpm_bin="$prefix/bin"
        export PATH="$pnpm_bin:$PATH"
        hash -r
    fi
    if [[ "$(pnpm --version)" != "$expected" ]]; then
        setup_problem "pnpm $expected could not be activated"
    else
        printf 'Using pnpm %s: %s\n' "$expected" "$(command -v pnpm)"
    fi
}

load_sdkman() {
    command_exists sdk && return 0
    local sdkman_dir="${SDKMAN_DIR:-${HOME}/.sdkman}"
    [[ -s "$sdkman_dir/bin/sdkman-init.sh" ]] || return 1
    SDKMAN_DIR="$sdkman_dir"
    export SDKMAN_DIR
    # SDKMAN! is implemented as shell functions, so scripts must load it explicitly.
    # Its init script probes optional shell variables without nounset-safe defaults.
    # shellcheck source=/dev/null
    set +u
    . "$sdkman_dir/bin/sdkman-init.sh"
    local sdk_exit=$?
    set -u
    [[ "$sdk_exit" -eq 0 ]] && command_exists sdk
}

sdkman_command() {
    # SDKMAN! functions also read optional variables without nounset-safe defaults.
    set +u
    sdk "$@"
    local sdk_exit=$?
    set -u
    return "$sdk_exit"
}

cached_sdkman_temurin() {
    local sdkman_dir="$1" java_expected="$2" candidate
    local -a candidates=()
    for candidate in \
        "$sdkman_dir"/candidates/java/"$java_expected"-tem \
        "$sdkman_dir"/candidates/java/"$java_expected".*-tem; do
        if [[ -d "$candidate" ]]; then
            candidates+=("$(basename "$candidate")")
        fi
    done
    ((${#candidates[@]})) || return 1
    # Newest first, including 25.0.10 ahead of 25.0.2. The keys work with BSD and GNU sort.
    printf '%s\n' "${candidates[@]}" | sort -t. -k1,1nr -k2,2nr -k3,3nr -k4,4nr
}

available_sdkman_temurin() {
    local java_expected="$1"
    sdkman_command list java 2>/dev/null | awk -F '|' -v major="$java_expected" '
        {
            identifier = $NF
            gsub(/[[:space:]]/, "", identifier)
            if (identifier ~ ("^" major "([.][[:alnum:].+_-]+)?-tem$")) {
                print identifier
            }
        }
    '
}

bootstrap_sdkman() {
    java_is_expected_temurin && return

    load_sdkman || true
    if ! command_exists sdk && [[ "$use_nvm" == false ]]; then
        return
    fi

    # When nvm owns Node.js, SDKMAN! owns Java. Do not install a second
    # multi-runtime manager solely to provide Temurin.
    use_sdkman=true
    local sdkman_dir="${SDKMAN_DIR:-${HOME}/.sdkman}"
    if ! command_exists sdk; then
        if [[ "$offline" == true ]]; then
            setup_problem "SDKMAN! is unavailable and Eclipse Temurin is not active"
            return
        fi
        section "Install SDKMAN!"
        local installer="$temp_root/sdkman-install.sh"
        if ! curl --fail --location --silent --show-error \
            'https://get.sdkman.io?ci=true&rcupdate=false' --output "$installer" ||
            ! bash "$installer" || ! load_sdkman; then
            setup_problem "SDKMAN! is missing and its installer failed"
            return
        fi
    fi

    local java_expected candidate candidates installed=false
    java_expected="$(expected_java_major)"
    if [[ "$offline" == true ]]; then
        candidates="$(cached_sdkman_temurin "$sdkman_dir" "$java_expected" || true)"
    else
        candidates="$(available_sdkman_temurin "$java_expected" || true)"
        if [[ -z "$candidates" ]]; then
            candidates="$(cached_sdkman_temurin "$sdkman_dir" "$java_expected" || true)"
        fi
    fi
    if [[ -z "$candidates" ]]; then
        setup_problem "SDKMAN! has no Eclipse Temurin $java_expected candidate available"
        return
    fi

    section "Install pinned Eclipse Temurin with SDKMAN!"
    # A newly listed SDKMAN! release can have an unavailable broker download.
    # Try the remaining releases of the required major, newest first as listed.
    while IFS= read -r candidate; do
        if [[ "$offline" == false && ! -d "$sdkman_dir/candidates/java/$candidate" ]]; then
            local previous_auto_answer="${sdkman_auto_answer-}"
            sdkman_auto_answer=true
            if ! sdkman_command install java "$candidate" < <(printf 'n\n'); then
                printf 'SDKMAN! could not download %s; trying the next Temurin %s release.\n' "$candidate" "$java_expected" >&2
                if [[ -n "$previous_auto_answer" ]]; then
                    sdkman_auto_answer="$previous_auto_answer"
                else
                    unset sdkman_auto_answer
                fi
                continue
            fi
            if [[ -n "$previous_auto_answer" ]]; then
                sdkman_auto_answer="$previous_auto_answer"
            else
                unset sdkman_auto_answer
            fi
        fi
        if sdkman_command use java "$candidate" >/dev/null && java_is_expected_temurin; then
            printf 'Using Eclipse Temurin: %s\n' "$candidate"
            installed=true
            break
        fi
    done <<< "$candidates"
    [[ "$installed" == true ]] || setup_problem "SDKMAN! could not install or activate Eclipse Temurin $java_expected"
}

bootstrap_mise() {
    [[ "${TESTING_TOOLBOX_MISE_ACTIVE:-false}" == "true" ]] && return

    local java_expected node_expected
    java_expected="$(expected_java_major)"
    node_expected="$(expected_node_major)"
    local runtimes=()
    if [[ "$use_sdkman" == false ]] && ! java_is_expected_temurin; then
        runtimes+=("java@temurin-$java_expected")
    fi
    if [[ "$use_nvm" == false ]] && ! node_is_expected_major; then
        runtimes+=("node@$node_expected")
    fi
    [[ ${#runtimes[@]} -gt 0 ]] || return 0

    local mise_bin=""
    if command_exists mise; then
        mise_bin="$(command -v mise)"
    elif [[ -x "${HOME}/.local/bin/mise" ]]; then
        mise_bin="${HOME}/.local/bin/mise"
    elif [[ "$offline" == false ]]; then
        section "Install mise"
        local installer="$temp_root/mise-install.sh"
        if curl --fail --location --silent --show-error https://mise.run --output "$installer" &&
            sh "$installer"; then
            mise_bin="${HOME}/.local/bin/mise"
        else
            setup_problem "mise is missing and its installer failed"
        fi
    else
        setup_problem "mise is missing and cannot be installed while offline"
    fi
    [[ -n "$mise_bin" && -x "$mise_bin" ]] || return

    section "Install pinned runtimes with mise"
    local runtime
    if [[ "$offline" == true ]]; then
        for runtime in "${runtimes[@]}"; do
            if ! "$mise_bin" where "$runtime" >/dev/null 2>&1; then
                setup_problem "mise does not have $runtime cached"
                return
            fi
        done
    else
        for runtime in "${runtimes[@]}"; do
            if ! "$mise_bin" install "$runtime"; then
                setup_problem "mise could not install $runtime"
                return
            fi
        done
    fi

    export TESTING_TOOLBOX_MISE_ACTIVE=true
    "$mise_bin" exec "${runtimes[@]}" -- "$script_path" ${original_args[@]+"${original_args[@]}"}
    exit $?
}

check_runtimes() {
    local java_expected node_expected java_output node_actual
    java_expected="$(expected_java_major)"
    node_expected="$(expected_node_major)"

    if ! command_exists java; then
        setup_problem "Java is unavailable; expected Eclipse Temurin $java_expected"
    else
        java_output="$(java -XshowSettings:properties -version 2>&1)"
        if ! printf '%s\n' "$java_output" | grep -Eq "java\.version = ${java_expected}([.]|$)"; then
            setup_problem "Java does not match the pinned major $java_expected"
        fi
        if ! printf '%s\n' "$java_output" | grep -Eqi 'Eclipse Adoptium|Temurin'; then
            setup_problem "Java is not an Eclipse Temurin build"
        fi
    fi

    if ! command_exists node; then
        setup_problem "Node.js is unavailable; expected major $node_expected"
    else
        node_actual="$(node --version | sed 's/^v//; s/[.].*$//')"
        if [[ "$node_actual" != "$node_expected" ]]; then
            setup_problem "Node.js major is $node_actual; expected $node_expected"
        fi
    fi

    if ! command_exists python3; then
        setup_problem "python3 is unavailable, so demo result files cannot be checked"
    fi
}

select_testcontainers_desktop_context() {
    [[ "$(uname -s)" == "Darwin" ]] || return 1
    [[ -z "${DOCKER_HOST:-}" && -z "${DOCKER_CONTEXT:-}" ]] || return 1
    local context endpoint
    for context in tcc tcd; do
        if docker context inspect "$context" >/dev/null 2>&1 && \
            docker --context "$context" info >/dev/null 2>&1; then
            export DOCKER_CONTEXT="$context"
            endpoint="$(docker context inspect "$context" --format '{{.Endpoints.docker.Host}}')"
            if [[ "$endpoint" == unix://* || "$endpoint" == tcp://* ]]; then
                export DOCKER_HOST="$endpoint"
            fi
            printf 'Using Testcontainers Desktop Docker context: %s\n' "$context"
            return 0
        fi
    done
    return 1
}

select_local_docker_context() {
    # The CLI's context is not inherited by Testcontainers' Java client.
    # Export the endpoint for both, without changing the user's active context.
    [[ -z "${DOCKER_HOST:-}" ]] || return 1
    local context endpoint
    while IFS= read -r context; do
        endpoint="$(docker context inspect "$context" --format '{{.Endpoints.docker.Host}}')"
        case "$endpoint" in
            unix://*|tcp://127.0.0.1:*|tcp://localhost:*) ;;
            *) continue ;;
        esac
        if docker --context "$context" info >/dev/null 2>&1; then
            export DOCKER_CONTEXT="$context" DOCKER_HOST="$endpoint"
            if [[ "$context" == colima || "$context" == colima-* ]]; then
                export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock
            fi
            printf 'Using Docker context: %s\n' "$context"
            return 0
        fi
    done < <(docker context ls --format '{{.Name}}')
    return 1
}

prepare_docker() {
    if ! command_exists docker && [[ "$(uname -s)" == "Darwin" && "$offline" == false ]] && command_exists brew; then
        if open -Ra 'Testcontainers Desktop' >/dev/null 2>&1; then
            section "Install the Docker command-line client"
            if ! brew install docker; then
                setup_problem "Homebrew could not install the Docker command-line client"
            fi
        else
            section "Install Docker Desktop"
            if ! brew install --cask docker; then
                setup_problem "Homebrew could not install Docker Desktop"
            fi
        fi
    fi

    if ! command_exists docker; then
        setup_problem "Docker is unavailable; the Testcontainers and Pumba demos cannot run"
        return
    fi

    if docker info >/dev/null 2>&1; then
        # Prefer the working active context before probing alternatives.
        # A caller that already set DOCKER_HOST does not need a context lookup.
        if [[ -z "${DOCKER_HOST:-}" ]]; then
            local active_context
            active_context="$(docker context show)"
            DOCKER_HOST="$(docker context inspect "$active_context" --format '{{.Endpoints.docker.Host}}')"
            export DOCKER_HOST
            if [[ "$active_context" == colima || "$active_context" == colima-* ]]; then
                export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock
            fi
        fi
    else
        select_testcontainers_desktop_context || select_local_docker_context || true
    fi
    if ! docker info >/dev/null 2>&1 && [[ "$(uname -s)" == "Darwin" ]] && \
        open -Ra 'Testcontainers Desktop' >/dev/null 2>&1; then
        section "Start Testcontainers Desktop"
        open -a 'Testcontainers Desktop' >/dev/null 2>&1 || true
        local attempt
        for attempt in $(seq 1 45); do
            select_testcontainers_desktop_context >/dev/null 2>&1 && break
            sleep 1
        done
    fi
    if ! docker info >/dev/null 2>&1 && [[ "$(uname -s)" == "Darwin" ]] && \
        open -Ra Docker >/dev/null 2>&1; then
        section "Start Docker Desktop"
        open -a Docker >/dev/null 2>&1 || true
        local attempt
        for attempt in $(seq 1 60); do
            docker info >/dev/null 2>&1 && break
            sleep 1
        done
    fi

    if ! docker info >/dev/null 2>&1; then
        setup_problem "the Docker client is installed, but its daemon is unavailable"
        return
    fi

    local podman_socket=""
    if ! system_docker_socket_ready && command_exists podman; then
        podman_socket="$(podman info --format '{{.Host.RemoteSocket.Path}}' 2>/dev/null || true)"
        if [[ -z "${DOCKER_HOST:-}" && -n "$podman_socket" && -S "$podman_socket" ]]; then
            export DOCKER_HOST="unix://$podman_socket"
        fi
    fi
}

system_docker_socket_ready() {
    [[ -S /var/run/docker.sock && -w /var/run/docker.sock ]]
}

docker_ready() {
    command_exists docker && docker info >/dev/null 2>&1
}

cache_image() {
    local image="$1"
    if [[ "$offline" == true ]]; then
        docker image inspect "$image" >/dev/null 2>&1 || {
            setup_problem "Docker image $image is not cached"
            return 1
        }
    elif ! docker pull "$image"; then
        setup_problem "Docker could not pull $image"
        return 1
    fi
}

prepare_docker_images() {
    docker_ready || return
    section "Cache Docker images"
    cache_image "alpine:3.25.1" || true
    cache_image "gaiaadm/pumba:1.6.0" || true
    cache_image "$pumba_nettools_image" || true
    cache_image "redis:8.12.2-alpine" || true
    cache_image "ghcr.io/shopify/toxiproxy:2.12.0" || true

    local client_image="testing-toolbox/pumba-client:3.25.1"
    if [[ "$offline" == true ]]; then
        if ! docker image inspect "$client_image" >/dev/null 2>&1; then
            setup_problem "the Pumba client image with iproute2 is not cached"
        fi
    else
        docker build --pull --tag "$client_image" - <<'DOCKERFILE' || \
            setup_problem "Docker could not build the Pumba client image"
FROM alpine:3.25.1
RUN apk add --no-cache iproute2
DOCKERFILE
    fi
}

pnpm_install() {
    local demo="$1"
    local options=(--frozen-lockfile)
    [[ "$offline" == true ]] && options+=(--offline)
    (cd "$repo_root/$demo" && pnpm install "${options[@]}")
}

prepare_node_dependencies() {
    command_exists pnpm || return
    local demo
    for demo in jest-fail-on-console jest-msw jest-parameterized webdriverio; do
        section "Install $demo dependencies"
        if ! pnpm_install "$demo"; then
            if [[ "$offline" == true ]]; then
                setup_problem "$demo dependencies could not be installed from the local pnpm store"
            else
                setup_problem "$demo dependencies could not be installed"
            fi
        elif ! (cd "$repo_root/$demo" && pnpm peers check); then
            setup_problem "$demo has unmet or conflicting peer dependencies"
        fi
    done

}

prepare_artillery_tools() {
    section "Prepare global Artillery and Mockoon CLI"
    if ! command_exists pnpm; then
        setup_problem "pnpm is unavailable for global Artillery preparation"
        return
    fi
    # pnpm 11+ puts global commands in PNPM_HOME/bin. Select it in this
    # subprocess without editing the user's shell startup files.
    if [[ -z "${PNPM_HOME:-}" ]]; then
        if [[ "$(uname -s)" == Darwin ]]; then
            export PNPM_HOME="$HOME/Library/pnpm"
        else
            export PNPM_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/pnpm"
        fi
    fi
    export PATH="$PNPM_HOME/bin:$PATH"
    hash -r
    if [[ "$offline" == false ]]; then
        # These HTTP scenarios need no browser downloads or native build hooks.
        if ! pnpm add -g --ignore-scripts artillery@2.0.34 @mockoon/cli@9.12.0; then
            setup_problem "pnpm could not install global Artillery and Mockoon CLI"
        fi
    fi
    if ! artillery --version || ! mockoon-cli --version; then
        setup_problem "global Artillery or Mockoon CLI is unavailable; reconnect and rerun preparation"
    fi
}

pinned_cli_version() {
    local package="$1" pin
    # Read the same package@version pins Renovate extracts from this script.
    pin="$(grep -Eo "${package}@[0-9][0-9A-Za-z.+-]*" "$script_path" | head -n 1 || true)"
    printf '%s\n' "${pin##*@}"
}

version_output_matches() {
    local output="$1" expected="$2" escaped
    escaped="${expected//./\\.}"
    [[ "$output" =~ (^|[^0-9A-Za-z.+-])${escaped}([^0-9A-Za-z.+-]|$) ]]
}

caller_cli_version() {
    (
        restore_original_environment
        "$1" --version
    )
}

check_terminal_artillery() {
    local expected_artillery expected_mockoon artillery_output mockoon_output
    expected_artillery="$(pinned_cli_version artillery)"
    expected_mockoon="$(pinned_cli_version '@mockoon/cli')"
    if [[ -z "$expected_artillery" || -z "$expected_mockoon" ]]; then
        reason "the pinned Artillery or Mockoon CLI version could not be read"
        return
    fi
    # Keep the reason in this shell. A subshell would hide it from the summary.
    if ! artillery_output="$(caller_cli_version artillery)" || \
        ! mockoon_output="$(caller_cli_version mockoon-cli)"; then
        reason "artillery or mockoon-cli is unavailable on the caller's PATH; run pnpm setup and reopen the terminal"
        return
    fi
    if ! version_output_matches "$artillery_output" "$expected_artillery"; then
        reason "artillery on the caller's PATH is not the pinned $expected_artillery"
        return
    fi
    if ! version_output_matches "$mockoon_output" "$expected_mockoon"; then
        reason "mockoon-cli on the caller's PATH is not the pinned $expected_mockoon"
        return
    fi
}

run_java_demo() {
    local demo="$1" expect_fail="${2:-}" may_fail="${3:-}"
    if ! command_exists java || ! command_exists python3; then
        reason "Java or python3 is unavailable"
        return
    fi
    if [[ "$demo" == "junit-testcontainers-toxiproxy" ]] && ! docker_ready; then
        reason "Docker is unavailable"
        return
    fi

    local options=(--continue --console=plain)
    [[ "$offline" == true ]] && options+=(--offline)
    # Gradle may fail before its clean task starts. Never accept old XML from
    # an earlier successful run as evidence that this invocation worked.
    rm -rf -- "$repo_root/$demo/build/test-results/test" || {
        reason "could not clear previous Gradle results"
        return
    }
    [[ "${TESTING_TOOLBOX_NETWORK_BLOCKED:-false}" == true ]] && options+=(--no-daemon)
    (cd "$repo_root/$demo" && ./gradlew clean test "${options[@]}") || true
    CHECK_EXPECT_FAIL="$expect_fail" CHECK_MAY_FAIL="$may_fail" \
        python3 "$checker" --format gradle \
        --path "$repo_root/$demo/build/test-results/test" --title "$demo" || \
        reason "the Gradle results did not match the demo's expected behavior"
}

run_jest_demo() {
    local demo="$1" expect_fail="${2:-}"
    if ! command_exists pnpm || ! command_exists python3; then
        reason "pnpm or python3 is unavailable"
        return
    fi
    local result="$temp_root/$demo-results.json"
    (cd "$repo_root/$demo" && pnpm test --ci --json --outputFile="$result") || true
    CHECK_EXPECT_FAIL="$expect_fail" python3 "$checker" --format jest \
        --path "$result" --title "$demo" || \
        reason "the Jest results did not match the demo's expected behavior"
}

flaky_status() {
    python3 - "$repo_root/webdriverio/_results_/allure-raw" <<'PY'
import glob
import json
import os
import sys

for path in glob.glob(os.path.join(sys.argv[1], "*-result.json")):
    with open(path, encoding="utf-8") as handle:
        result = json.load(handle)
    if result.get("name") == "should login with valid credentials sometimes":
        print(result.get("status", ""))
        break
PY
}

failed_video_source() {
    python3 - "$repo_root/webdriverio/_results_/allure-raw" <<'PY'
import glob
import json
import os
import sys

for path in glob.glob(os.path.join(sys.argv[1], "*-result.json")):
    with open(path, encoding="utf-8") as handle:
        result = json.load(handle)
    if result.get("name") != "should login with valid credentials failing":
        continue
    attachments = list(result.get("attachments", []))
    for step in result.get("steps", []):
        attachments.extend(step.get("attachments", []))
    for attachment in attachments:
        if attachment.get("type") == "video/webm":
            print(attachment.get("source", ""))
            raise SystemExit
PY
}

verify_flaky_report() {
    local report_dir="$1"
    python3 - "$report_dir" <<'PY'
import glob
import json
import os
import sys

report = sys.argv[1]
test_case = None
for path in glob.glob(os.path.join(report, "data", "test-cases", "*.json")):
    with open(path, encoding="utf-8") as handle:
        result = json.load(handle)
    if result.get("name") == "should login with valid credentials sometimes":
        test_case = result
        break
if test_case is None:
    raise SystemExit("the random flaky test is missing from the report")
marked_flaky = test_case.get("flaky") is True
# Read the history the test case itself carries. Allure 2.46 leaves its
# historyId null and keys history.json by a test hash plus a parameter hash,
# so a lookup by historyId finds nothing.
history_items = test_case.get("extra", {}).get("history", {}).get("items", [])
statuses = [item.get("status") for item in history_items]
passes = statuses.count("passed")
failures = statuses.count("failed")
if passes < 3 or failures < 3:
    raise SystemExit(f"the random test history has {passes} passes and {failures} failures; expected at least 3 of each")
if not marked_flaky:
    raise SystemExit("Allure did not mark the random test as flaky")
print(f"Verified Allure Flaky mark with history: {passes} passed, {failures} failed")
PY
}

prepare_ffmpeg() {
    if [[ -z "${FFMPEG_PATH:-}" ]] && ! command_exists ffmpeg; then
        if command_exists brew; then
            brew install ffmpeg || return 1
        elif command_exists mise; then
            local binary
            binary="$(mise exec ffmpeg@latest -- which ffmpeg)" || return 1
            export FFMPEG_PATH="$binary"
        fi
    fi
    "${FFMPEG_PATH:-ffmpeg}" -version >/dev/null 2>&1
}

check_webdriverio_types() {
    # WebdriverIO strips types without checking them. CI runs the same command.
    # Type checking uses the installed compiler and does not need the network.
    (cd "$repo_root/webdriverio" && pnpm exec tsc) || {
        reason "WebdriverIO type checking failed"
        return 1
    }
}

run_webdriverio() {
    local report_dir="$repo_root/webdriverio/allure-report"
    local report="$report_dir/index.html"
    if [[ "$offline" == true ]]; then
        if command_exists pnpm; then
            check_webdriverio_types || return
        fi
        if [[ ! -s "$report" ]] || ! verify_flaky_report "$report_dir"; then
            report_dir="$repo_root/webdriverio/allure-report-reference"
            report="$report_dir/index.html"
        fi
        if [[ ! -s "$report" ]] || ! verify_flaky_report "$report_dir"; then
            reason "neither the generated nor checked-in Allure report marks the random test as flaky with representative history"
            return
        fi
        not_checked+=("webdriverio browser run: the public demo site needs internet; $(basename "$report_dir") is ready")
        prepared_report_dir="$report_dir"
        printf 'Offline report: %s\n' "$report"
        return 0
    fi
    if ! command_exists pnpm || ! command_exists java || ! command_exists python3; then
        reason "pnpm, Java, or python3 is unavailable"
        return
    fi
    check_webdriverio_types || return

    if ! prepare_ffmpeg; then
        reason "install FFmpeg for the WebdriverIO video reporter or set FFMPEG_PATH to its executable"
        return
    fi

    mkdir -p "$repo_root/webdriverio/allure-report"
    if [[ ! -d "$repo_root/webdriverio/allure-report/history" ]]; then
        cp -R "$repo_root/webdriverio/allure-report-reference/history" \
            "$repo_root/webdriverio/allure-report/"
    fi

    local required_each=3 max_attempts=30 passes=0 failures=0 attempt status run_log
    local all_runs_ok=true
    for attempt in $(seq 1 "$max_attempts"); do
        printf '\nWebDriverIO history run %s of at most %s\n' "$attempt" "$max_attempts"
        run_log="$temp_root/webdriverio-$attempt.log"
        # Clear previous output ourselves: pnpm can fail before the npm clean
        # script runs. Such a launch must never count an earlier run's results.
        if ! rm -rf -- "$repo_root/webdriverio/_results_/allure-raw"; then
            reason "could not clear previous WebDriverIO results"
            return
        fi
        # Headless preparation avoids competing visible Chrome sessions losing
        # keyboard focus on macOS. The demo's direct pnpm test stays visible.
        (cd "$repo_root/webdriverio" && \
            WDIO_HEADLESS=true ALLURE_BUILD_OFFSET="$attempt" pnpm test) \
            >"$run_log" 2>&1 || true
        if ! CHECK_EXPECT_FAIL='should login with valid credentials failing' \
            CHECK_MAY_FAIL='should login with valid credentials sometimes::Random failure triggered' \
            python3 "$checker" --format allure \
            --path "$repo_root/webdriverio/_results_/allure-raw" \
            --title "webdriverio history run $attempt"; then
            tail -n 100 "$run_log" >&2
            all_runs_ok=false
            break
        fi
        status="$(flaky_status)"
        case "$status" in
            passed) passes=$((passes + 1)) ;;
            failed) failures=$((failures + 1)) ;;
            *) all_runs_ok=false; last_reason="the random flaky test had unexpected status '$status'"; break ;;
        esac
        printf 'Random test history from this preparation: %s passed, %s failed\n' "$passes" "$failures"
        if [[ "$passes" -ge "$required_each" && "$failures" -ge "$required_each" ]] && \
            verify_flaky_report "$repo_root/webdriverio/allure-report"; then
            break
        fi
    done

    if [[ "$all_runs_ok" != true ]]; then
        reason "${last_reason:-a WebDriverIO run did not match the expected results}"
        return
    fi
    if [[ "$passes" -lt "$required_each" || "$failures" -lt "$required_each" ]]; then
        reason "the random flaky test did not produce at least $required_each passes and failures in $max_attempts runs"
        return
    fi
    if [[ ! -s "$report" ]]; then
        reason "WebDriverIO did not generate the Allure report"
        return
    fi
    if ! verify_flaky_report "$repo_root/webdriverio/allure-report"; then
        reason "the Allure report does not mark the random test as flaky with representative history"
        return
    fi

    local video_source
    video_source="$(failed_video_source)"
    if [[ -z "$video_source" || ! -s "$repo_root/webdriverio/_results_/allure-raw/$video_source" ]]; then
        reason "the deliberate WebDriverIO failure has no video attachment"
        return
    fi
    if ! "${FFMPEG_PATH:-ffmpeg}" -v error -xerror \
        -i "$repo_root/webdriverio/_results_/allure-raw/$video_source" -f null -; then
        reason "the deliberate failure's video is not playable"
        return
    fi
    printf 'Presentation report: %s\n' "$report"
    prepared_report_dir="$report_dir"
}

check_terminal_report() {
    if [[ -z "$prepared_report_dir" ]]; then
        reason "no verified Allure report is available to open"
        return
    fi
    local log="$temp_root/terminal-report.log" pid status
    # Test the command printed to the presenter with the caller's PATH and Java,
    # not the runtimes that bootstrap selected inside this script.
    set -m
    (
        restore_original_environment
        # Avoid opening a disposable browser tab for this HTTP probe.
        export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Djava.awt.headless=true"
        cd "$repo_root/webdriverio" || exit 1
        printf 'Terminal pnpm: %s\n' "$(command -v pnpm)"
        exec pnpm run report "$prepared_report_dir" --host 127.0.0.1 --port 0
    ) >"$log" 2>&1 &
    pid=$!
    set +m
    python3 - "$log" "$pid" <<'PY'
from html.parser import HTMLParser
from pathlib import Path
import os
import re
import sys
import time
from urllib.request import build_opener, ProxyHandler

class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        value = attrs.get("src") if tag == "script" else attrs.get("href") if tag == "link" else None
        if value and not value.startswith(("https:", "http:", "//")):
            self.paths.append(value)

log, pid = Path(sys.argv[1]), int(sys.argv[2])
client = build_opener(ProxyHandler({}))
deadline = time.monotonic() + 30
while time.monotonic() < deadline:
    output = log.read_text(errors="replace") if log.exists() else ""
    match = re.search(r"http://127[.]0[.]0[.]1:\d+", output)
    if match:
        base = match.group(0) + "/"
        with client.open(base, timeout=5) as response:
            html = response.read().decode()
        if "Allure" not in html:
            raise SystemExit("the report command did not serve an Allure report")
        assets = Assets()
        assets.feed(html)
        for path in assets.paths:
            with client.open(base + path, timeout=5) as response:
                if not response.read(1):
                    raise SystemExit(f"empty report asset: {path}")
        print("Caller environment: pnpm run report served Allure and its entry assets over HTTP")
        break
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        raise SystemExit("pnpm run report exited before starting its server")
    time.sleep(0.1)
else:
    raise SystemExit("pnpm run report did not start within 30 seconds")
PY
    status=$?
    stop_backend "$pid"
    if [[ "$status" -ne 0 ]]; then
        tail -n 60 "$log" >&2
        reason "pnpm run report failed in the caller's environment; repair that installed launcher, not just the preflight PATH; see $diagnostic_root/checks/terminal-report.log"
    fi
}

backend_port_in_use() {
    # localhost may answer on IPv4 or IPv6. Any listener on 3000 is enough to
    # make the demo backend fail to bind.
    python3 - <<'PY'
import socket

for host, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(0.3)
    try:
        if sock.connect_ex((host, 3000)) == 0:
            raise SystemExit(0)
    except OSError:
        pass
    finally:
        sock.close()
raise SystemExit(1)
PY
}

wait_for_backend() {
    local backend_pid="$1" backend_log="$2"
    local attempt
    for attempt in $(seq 1 30); do
        # A response on port 3000 is not enough: another process may own the
        # port while this backend is still on its way to failing to bind.
        if ! kill -0 "$backend_pid" >/dev/null 2>&1; then
            return 1
        fi
        if grep -q 'Server started on port 3000' "$backend_log" &&
            curl --silent --fail http://localhost:3000/posts >/dev/null 2>&1; then
            kill -0 "$backend_pid" >/dev/null 2>&1 && return 0
            return 1
        fi
        sleep 1
    done
    return 1
}

stop_backend() {
    local pid="$1"
    # Stop the whole process group, including any children of the launcher.
    kill -- "-$pid" >/dev/null 2>&1 || true
    wait "$pid" >/dev/null 2>&1 || true
}

run_artillery_from() {
    local workdir="$1" data="$2" simple_yml="$3" complex_yml="$4" prefix="$5"
    local backend_log="$temp_root/${prefix}-mockoon-cli.log"
    local simple="$temp_root/${prefix}-simple.json"
    local complex="$temp_root/${prefix}-complex.json"
    local simple_log="$temp_root/${prefix}-simple.log"
    local complex_log="$temp_root/${prefix}-complex.log"
    if backend_port_in_use; then
        reason "port 3000 is already in use, so the Artillery preflight will not send requests to a backend it did not start"
        return
    fi
    # Job control puts the backend in a process group of its own, which is what
    # stop_backend signals.
    set -m
    (cd "$workdir" && mockoon-cli start --data "$data" --disable-log-to-file) >"$backend_log" 2>&1 &
    local backend_pid=$!
    set +m
    if ! wait_for_backend "$backend_pid" "$backend_log"; then
        stop_backend "$backend_pid"
        tail -n 100 "$backend_log" >&2
        if backend_port_in_use; then
            reason "port 3000 is already in use, so the Artillery preflight will not send requests to a backend it did not start; see $diagnostic_root/checks/${backend_log##*/}"
        else
            reason "mockoon-cli did not start from $workdir; see $diagnostic_root/checks/${backend_log##*/}"
        fi
        return
    fi

    (cd "$workdir" && artillery run \
        --overrides '{"config":{"phases":[{"duration":5,"arrivalRate":5}]}}' \
        --output "$simple" "$simple_yml") >"$simple_log" 2>&1 || true
    (cd "$workdir" && artillery run \
        --overrides '{"config":{"phases":[{"duration":10,"arrivalRate":2}]}}' \
        --output "$complex" "$complex_yml") >"$complex_log" 2>&1 || true
    stop_backend "$backend_pid"
    # The stopped backend can hold the port for a moment.
    local attempt
    for attempt in $(seq 1 10); do
        backend_port_in_use || break
        sleep 1
    done

    local ok=true
    if ! python3 "$checker" --format artillery --path "$simple" \
        --title "artillery $simple_yml"; then
        tail -n 100 "$simple_log" >&2
        ok=false
    fi
    if ! python3 "$checker" --format artillery --path "$complex" \
        --title "artillery $complex_yml"; then
        tail -n 100 "$complex_log" >&2
        ok=false
    fi
    [[ "$ok" == true ]]
}

run_artillery() {
    if ! command_exists artillery || ! command_exists mockoon-cli || ! command_exists curl || ! command_exists python3; then
        reason "artillery, mockoon-cli, curl, or python3 is unavailable"
        return
    fi
    local ok=true
    # README commands use root-relative paths from the repository root and
    # demo-folder paths from inside artillery/. Check both, online and offline.
    run_artillery_from "$repo_root" artillery/backend/mockoon.json \
        artillery/simple.yml artillery/complex.yml artillery-root || ok=false
    run_artillery_from "$repo_root/artillery" backend/mockoon.json \
        simple.yml complex.yml artillery-folder || ok=false
    [[ "$ok" == true ]] && return
    # Keep a more specific reason, such as an occupied port.
    [[ -z "$last_reason" ]] || return 1
    reason "the Artillery reports did not contain healthy requests and responses"
}

docker_socket_path() {
    # This is a bind source inside the daemon, which can differ from the host's
    # client endpoint. Reuse Testcontainers' explicit daemon socket override.
    if [[ -n "${TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE:-}" ]]; then
        printf '%s\n' "$TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE"
        return
    fi
    local host="${DOCKER_HOST:-}" context="${DOCKER_CONTEXT:-}"
    [[ -n "$context" ]] || context="$(docker context show 2>/dev/null || true)"
    if [[ "$context" == colima || "$context" == colima-* ]]; then
        # Bind sources are resolved inside Colima's VM, not on the macOS host.
        printf '%s\n' /var/run/docker.sock
        return
    fi
    if [[ "$host" == unix://* ]]; then
        printf '%s\n' "${host#unix://}"
        return
    fi
    host="$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)"
    if [[ "$host" == unix://* ]]; then
        printf '%s\n' "${host#unix://}"
    elif [[ "$host" == tcp://* && ("$context" == tcc || "$context" == tcd) ]]; then
        # Docker resolves bind sources inside Testcontainers Desktop's Linux runtime.
        printf '%s\n' /var/run/docker.sock
    elif [[ -S /var/run/docker.sock ]]; then
        printf '%s\n' /var/run/docker.sock
    fi
}

run_pumba() {
    if ! docker_ready; then
        reason "Docker is unavailable"
        return
    fi
    local socket context
    socket="$(docker_socket_path)"
    context="${DOCKER_CONTEXT:-$(docker context show 2>/dev/null || true)}"
    if [[ -z "$socket" ]] || \
        [[ ! -S "$socket" && -z "${TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE:-}" && "$context" != tcc && "$context" != tcd && "$context" != colima && "$context" != colima-* ]]; then
        reason "the Docker Unix socket could not be found for Pumba"
        return
    fi

    local suffix network network_id target client log label
    suffix="$(basename "$temp_root" | tr -cd '[:alnum:]')"
    label="testing-toolbox.pumba=$suffix"
    network="toolbox-chaos-$suffix"
    target="toolbox-target-$suffix"
    client="toolbox-client-$suffix"
    log="$temp_root/ping.log"
    local client_created=false ok=true

    if ! "$repo_root/pumba/cleanup.sh" "$suffix"; then
        reason "previous Pumba demo resources could not be cleaned up"
        return
    fi
    if ! network_id="$(docker network create --label "$label" "$network")"; then
        ok=false
        last_reason="Docker could not create the Pumba demo network"
    fi
    if [[ "$ok" == true ]] && ! docker run --pull=never -d --name "$target" \
        --label "$label" --network "$network_id" alpine:3.25.1 sleep 600; then
        [[ -n "$last_reason" ]] || last_reason="Docker could not start the Pumba target"
        ok=false
    fi
    if [[ "$ok" == true ]] && docker run --pull=never -d --name "$client" \
        --label "$label" --network "$network_id" testing-toolbox/pumba-client:3.25.1 ping "$target"; then
        client_created=true
    else
        [[ -n "$last_reason" ]] || last_reason="Docker could not start the Pumba ping client"
        ok=false
    fi

    local attempt
    if [[ "$ok" == true ]]; then
        for attempt in $(seq 1 30); do
            docker logs "$client" 2>&1 | grep -q 'bytes from' && break
            sleep 1
        done
        if ! docker logs "$client" 2>&1 | grep -q 'bytes from'; then
            last_reason="the Pumba client did not start receiving ping replies"
            ok=false
        fi
    fi
    local pumba_options=(--pull=never --rm --label "$label")
    if [[ "$socket" == *podman* ]]; then
        pumba_options+=(--security-opt label=disable)
    fi
    local delay_output="" delay_status=0
    if [[ "$ok" == true ]]; then
        delay_output="$(docker run \
            "${pumba_options[@]}" -v "$socket:/var/run/docker.sock" gaiaadm/pumba:1.6.0 \
            netem --duration 15s --tc-image "$pumba_nettools_image" --pull-image=false \
            delay --time 3000 "$client" 2>&1)" || delay_status=$?
        if [[ -n "$delay_output" ]]; then
            printf '%s\n' "$delay_output"
        fi
        if [[ "$delay_status" -ne 0 ]]; then
            if [[ "$delay_output" == *"qdisc kind is unknown"* ]]; then
                last_reason="Pumba could not apply the network delay: ${delay_output}. Check netem support on the container host."
            else
                last_reason="Pumba could not apply the network delay"
            fi
            ok=false
        fi
    fi
    if [[ "$client_created" == true ]]; then
        docker logs "$client" >"$log" 2>&1 || true
    fi

    if ! "$repo_root/pumba/cleanup.sh" "$suffix"; then
        last_reason="Pumba demo resources could not be cleaned up"
        ok=false
    fi

    if [[ "$ok" == true ]] && ! grep -qE \
        'time=([3-9][0-9]{3}|[1-9][0-9]{4,})([.][0-9]+)? ms' "$log"; then
        last_reason="the ping log did not contain a delay of at least 3 seconds"
        ok=false
    fi
    [[ "$ok" == true ]] || reason "$last_reason"
}

check_worktree() {
    local after_status
    after_status="$(git -C "$repo_root" status --porcelain=v1 --untracked-files=all)"
    if [[ "$after_status" != "$before_status" ]]; then
        printf '%s\n' 'Worktree before the run:' "$before_status" \
            'Worktree after the run:' "$after_status" >&2
        reason "the checks changed tracked or untracked repository files"
    fi
}

print_items() {
    local heading="$1"
    shift
    printf '%s\n' "$heading"
    if [[ $# -eq 0 ]]; then
        printf '  (none)\n'
        return
    fi
    local item
    for item in "$@"; do
        printf '  - %s\n' "$item"
    done
}

restore_original_environment() {
    export PATH="$original_path"
    unset TESTING_TOOLBOX_MISE_ACTIVE DOCKER_HOST DOCKER_CONTEXT TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE JAVA_HOME
    [[ -z "$original_java_home" ]] || export JAVA_HOME="$original_java_home"
    [[ -z "$original_docker_host" ]] || export DOCKER_HOST="$original_docker_host"
    [[ -z "$original_docker_context" ]] || export DOCKER_CONTEXT="$original_docker_context"
    [[ -z "$original_socket_override" ]] || export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE="$original_socket_override"
    hash -r
}

run_offline_verification() (
    # A subprocess starts runtime selection afresh. Do not inherit Docker context
    # or nvm state that this run repaired only in its own shell.
    restore_original_environment
    if [[ "$(uname -s)" == Darwin ]]; then
        printf 'Checking offline with external connections blocked; localhost and Docker sockets remain available.\n'
        # Seatbelt's localhost rule rejects Java's IPv4-mapped IPv6 sockets.
        # Use IPv4 for this verification process, including its fresh Gradle daemon.
        export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Djava.net.preferIPv4Stack=true"
        TESTING_TOOLBOX_OFFLINE=true TESTING_TOOLBOX_NETWORK_BLOCKED=true \
            /usr/bin/sandbox-exec -f "$repo_root/.github/scripts/offline.sb" \
            "$script_path" --no-codex
    else
        printf 'Checking offline using cached dependencies and images.\n'
        TESTING_TOOLBOX_OFFLINE=true "$script_path" --no-codex
    fi
)

verify_offline() {
    local status
    run_offline_verification >"$diagnostic_root/offline-verification.log" 2>&1
    status=$?
    tail -n 35 "$diagnostic_root/offline-verification.log"
    if [[ "$status" -ne 0 ]]; then
        reason "offline verification failed; see $diagnostic_root/offline-verification.log"
    fi
}

write_codex_prompt() {
    local prompt_file="$1"
    local attempt
    for attempt in $(seq 1 50); do
        grep -Fq 'The preparation is incomplete.' "$preflight_log" 2>/dev/null && break
        sleep 0.1
    done
    python3 "$repo_root/.github/scripts/preflight_history.py" \
        --repo "$repo_root" --current "$diagnostic_root" \
        --root "$diagnostic_parent" --root "$temp_parent" --root /private/tmp \
        >"$diagnostic_root/recent-runs.md"
    {
        printf '%s\n' \
            'Get this testing-toolbox presentation environment ready. The preflight below ran and found problems.' \
            '' \
            "Repository: $repo_root" \
            "Machine: $(uname -a)" \
            "Offline mode: $offline" \
            "Saved per-command logs and results: $diagnostic_root/checks" \
            '' \
            'Setup problems:'
        local item
        for item in ${setup_problems[@]+"${setup_problems[@]}"}; do printf -- '- %s\n' "$item"; done
        [[ ${#setup_problems[@]} -gt 0 ]] || printf '%s\n' '- none'
        printf '%s\n' '' 'Failed checks:'
        for item in ${failed[@]+"${failed[@]}"}; do printf -- '- %s\n' "$item"; done
        [[ ${#failed[@]} -gt 0 ]] || printf '%s\n' '- none'
        printf '%s\n' '' 'Checks skipped because of the environment:'
        for item in ${not_checked[@]+"${not_checked[@]}"}; do printf -- '- %s\n' "$item"; done
        [[ ${#not_checked[@]} -gt 0 ]] || printf '%s\n' '- none'
        printf '%s\n' \
            '' \
            'Diagnose and fix the machine or repository as needed, then rerun:' \
            '  .github/scripts/check_all_demos.sh --no-codex' \
            '' \
            'Keep working until that command passes, or report the exact external blocker.' \
            'An online pass alone is insufficient. The preflight must also pass its full offline verification.' \
            'Reproduce the original offline failures before fixing them. Compare the recent run summaries and previous repair outcomes below for recurring causes.' \
            'Verify from a fresh non-interactive shell, including a PATH with an older package manager before nvm. Never repair only the current shell.' \
            'Also verify the presenter commands outside the bootstrapped preflight environment, especially cd webdriverio && pnpm run report. Repair an obsolete launcher through its owning package manager; do not patch the pnpm .tools cache.' \
            'You may install tools and start local services. Do not commit, push, or merge.' \
            'The worktree may contain temporary changes made while presenting the demos.' \
            'Preserve unrelated work, but you may restore a changed file or hunk to HEAD when it is a temporary talk change that caused a reported failure.' \
            'Report exactly which uncommitted changes you discarded.' \
            'Make the smallest durable fix. Update the preflight or its documented contract when the cause can recur.' \
            'Do not patch a cache or generated file solely to make this one run pass. Work quickly, but do not skip the final complete preflight.' \
            'Preserve deliberate demo failures and presenter comments. Keep demo code suitable for production copy and paste.' \
            'Do not replace the WebDriverIO target with a local fake. Its live run needs internet during preparation.' \
            'For an offline talk, use the generated webdriverio/allure-report or the checked-in allure-report-reference and open it beforehand.'
        printf '%s\n' '' 'Complete preflight log:' '```text'
        cat "$preflight_log"
        printf '%s\n' '```'
        cat "$diagnostic_root/recent-runs.md"
        printf '%s\n' '' 'Worktree state before the preflight:' '```text'
        printf '%s\n' "${before_status:-clean}"
        printf '%s\n' '```'
    } >"$prompt_file"
}

wait_for_reconnect() {
    printf '\nWaiting for internet access before offering the Codex repair. Press Ctrl+C to stop.\n' >&2
    until internet_is_reachable; do
        sleep 5
    done
    # Keep the failed run's mode for the repair prompt and saved diagnostics.
    printf 'Internet access restored.\n' >&2
}

find_codex() {
    if command_exists codex; then
        command -v codex
        return
    fi

    local candidate pnpm_bin
    local -a candidates=(
        "${HOME}/.local/bin/codex"
        "${HOME}/.codex/packages/standalone/current/bin/codex"
        "${HOME}/.volta/bin/codex"
    )
    # pnpm 11 and 12 put global binaries in PNPM_HOME/bin. Older installs used PNPM_HOME itself.
    if [[ -n "${PNPM_HOME:-}" ]]; then
        candidates+=("${PNPM_HOME}/bin/codex" "${PNPM_HOME}/codex")
    fi
    candidates+=(
        "${HOME}/Library/pnpm/bin/codex"
        "${HOME}/Library/pnpm/codex"
        "${XDG_DATA_HOME:-${HOME}/.local/share}/pnpm/bin/codex"
        "${XDG_DATA_HOME:-${HOME}/.local/share}/pnpm/codex"
        "${HOME}/.bun/bin/codex"
        /opt/homebrew/bin/codex
        /usr/local/bin/codex
        "${NVM_DIR:-${HOME}/.nvm}"/versions/node/*/bin/codex
    )
    for candidate in "${candidates[@]}"; do
        if [[ -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return
        fi
    done

    # `pnpm bin -g` prints the global bin directory itself, and fails when PNPM_HOME
    # is unset, which the guard turns into an empty result and the next lookup.
    if command_exists pnpm; then
        pnpm_bin="$(pnpm bin -g 2>/dev/null || true)"
        candidate="$pnpm_bin/codex"
        if [[ -n "$pnpm_bin" && -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return
        fi
    fi

    if [[ -x "${SHELL:-}" ]]; then
        candidate="$("$SHELL" -lic 'command -v codex' 2>/dev/null | tail -n 1)"
        if [[ -x "$candidate" ]]; then
            printf '%s\n' "$candidate"
            return
        fi
    fi
    return 1
}

offer_codex_fix() {
    local automatic="$1"
    codex_bin="$(find_codex || true)"
    if [[ -z "$codex_bin" ]]; then
        printf '\nCodex is not installed, so the script cannot offer an automatic repair.\n' >&2
        return 1
    fi

    local run_codex=false
    if [[ "$automatic" == true ]]; then
        run_codex=true
    elif [[ "$allow_codex_prompt" == true && "$interactive_terminal" == true ]]; then
        local answer
        printf '\nAsk Codex to fix these problems with --yolo? [y/N] ' >/dev/tty
        read -r answer </dev/tty
        case "$answer" in
            y|Y|yes|YES|Yes) run_codex=true ;;
        esac
    fi
    [[ "$run_codex" == true ]] || return 1

    local prompt_file codex_status
    prompt_file="$diagnostic_root/codex-prompt.md"
    write_codex_prompt "$prompt_file"

    section "Codex repair"
    printf 'Codex output will be saved to %s\n' "$codex_log"
    # Reconnection allows repair downloads even if the failed run explicitly
    # requested offline mode. The prompt and run metadata retain that failure mode.
    unset TESTING_TOOLBOX_OFFLINE TESTING_TOOLBOX_NETWORK_BLOCKED
    "$codex_bin" exec --yolo --color never -C "$repo_root" \
        --output-last-message "$diagnostic_root/codex-last-message.txt" - \
        <"$prompt_file" 2>&1 | tee "$codex_log"
    codex_status="${PIPESTATUS[0]}"
    if [[ "$codex_status" -ne 0 ]]; then
        printf 'Codex exited with status %s. Inspect %s\n' "$codex_status" "$codex_log" >&2
    fi

    printf '\nCodex finished. Rerunning the complete preflight without another Codex handoff.\n'
    if [[ -n "$terminal_state" ]]; then
        stty "$terminal_state" </dev/tty >/dev/tty 2>&1 || stty sane </dev/tty >/dev/tty 2>&1 || true
    fi
    cleanup
    trap - EXIT
    restore_original_environment
    if [[ "$interactive_terminal" == true ]]; then
        exec "$script_path" --no-codex </dev/tty >/dev/tty 2>&1
    fi
    exec "$script_path" --no-codex
}

main() {
    cd "$repo_root" || exit 1
    temp_parent="$(cd "${TMPDIR:-/tmp}" && pwd -P)" || exit 1
    temp_root="$(mktemp -d "$temp_parent/testing-toolbox.XXXXXX")"
    diagnostic_parent="$(git rev-parse --git-path testing-toolbox-preflight)"
    mkdir -p "$diagnostic_parent" || exit 1
    diagnostic_parent="$(cd "$diagnostic_parent" && pwd -P)"
    diagnostic_root="$(mktemp -d "$diagnostic_parent/run-$(date +%Y%m%d-%H%M%S).XXXXXX")"
    printf '%s\n' "$repo_root" >"$diagnostic_root/repository.txt"
    printf '%s\n' running >"$diagnostic_root/status.txt"
    preflight_log="$diagnostic_root/preflight.log"
    codex_log="$diagnostic_root/codex-repair.log"
    if [[ -t 0 && -t 1 ]]; then
        interactive_terminal=true
        terminal_state="$(stty -g </dev/tty 2>/dev/null || true)"
    fi
    exec > >(tee "$preflight_log") 2>&1
    printf 'Diagnostic logs: %s\n' "$diagnostic_root"

    if is_online; then
        offline=false
        printf 'Internet access detected. Dependencies and demo assets will be refreshed.\n'
    else
        offline=true
        printf 'Offline mode. Cached dependencies and the saved Allure report will be checked.\n'
    fi
    printf '%s\n' "$offline" >"$diagnostic_root/offline.txt"

    bootstrap_nvm
    bootstrap_sdkman
    bootstrap_mise
    bootstrap_pnpm
    before_status="$(git status --porcelain=v1 --untracked-files=all)"
    record "Visible root directories are runnable demos" check_root_layout
    check_runtimes
    prepare_docker
    prepare_docker_images
    prepare_node_dependencies
    prepare_artillery_tools

    record "junit-assertj" run_java_demo junit-assertj \
        'PersonRepositoryTest[.]getPeopleBornIn::Smith'
    record "junit-awaitility" run_java_demo junit-awaitility
    record "junit-datafaker" run_java_demo junit-datafaker
    record "junit-instancio" run_java_demo junit-instancio
    record "junit-mockito" run_java_demo junit-mockito
    record "junit-mockserver" run_java_demo junit-mockserver
    record "junit-parameterized" run_java_demo junit-parameterized
    record "junit-pioneer" run_java_demo junit-pioneer \
        'alpha = false \| numeric = false \| uppercase = false \| symbols = false::IllegalArgumentException' \
        'PasswordGeneratorTest::must contain|to contain at least one'
    record "junit-testcontainers-toxiproxy" run_java_demo junit-testcontainers-toxiproxy

    record "jest-fail-on-console" run_jest_demo jest-fail-on-console \
        'should fail on error::console[.]error'
    record "jest-msw" run_jest_demo jest-msw
    record "jest-parameterized" run_jest_demo jest-parameterized
    record "webdriverio" run_webdriverio
    record "Terminal report command" check_terminal_report
    record "Terminal Artillery commands" check_terminal_artillery
    record "artillery" run_artillery
    record "pumba" run_pumba
    if [[ "$offline" == false ]]; then
        record "Offline readiness" verify_offline
    fi
    record "Worktree remains unchanged" check_worktree
    save_diagnostics

    section "Summary"
    {
        # Bash 3.2 with nounset treats empty arrays as unset. Preserve zero args.
        print_items "Passed checks:" ${passed[@]+"${passed[@]}"}
        print_items "Setup problems:" ${setup_problems[@]+"${setup_problems[@]}"}
        print_items "Failed checks:" ${failed[@]+"${failed[@]}"}
        print_items "Not checked:" ${not_checked[@]+"${not_checked[@]}"}
    } >"$diagnostic_root/summary.txt"
    cat "$diagnostic_root/summary.txt"
    printf '\nDiagnostic logs: %s\n' "$diagnostic_root"

    if [[ ${#setup_problems[@]} -eq 0 && ${#failed[@]} -eq 0 ]]; then
        printf '%s\n' passed >"$diagnostic_root/status.txt"
        printf '\nAll locally runnable demos and the offline Allure report passed.\n'
        if [[ "$prepared_report_dir" == "$repo_root/webdriverio/allure-report" ]]; then
            printf 'Before the talk, run (cd webdriverio && pnpm run report) and leave the report open.\n'
        else
            printf 'Before the talk, run (cd webdriverio && pnpm run report allure-report-reference) and leave the report open.\n'
        fi
        return 0
    fi

    printf '%s\n' failed >"$diagnostic_root/status.txt"
    printf '\nThe preparation is incomplete. Every known problem is listed above.\n' >&2
    if [[ "$offline" == true ]]; then
        if [[ "$allow_codex_prompt" != true ]] || \
            [[ "$interactive_terminal" != true && "$fix_with_codex" != true ]]; then
            printf '%s\n' \
                'Reconnect to the internet, then let Codex repair the remaining setup with:' \
                '  .github/scripts/check_all_demos.sh --fix-with-codex' >&2
            return 1
        fi
        wait_for_reconnect
        if [[ "$fix_with_codex" == true ]]; then
            offer_codex_fix true
        else
            offer_codex_fix false || true
        fi
        return 1
    fi
    if [[ "$fix_with_codex" == true ]]; then
        offer_codex_fix true
    elif [[ "$allow_codex_prompt" == true ]]; then
        offer_codex_fix false || true
    fi
    return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
