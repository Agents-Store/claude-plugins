# bash completion for shopctl                              -*- shell-script -*-

__shopctl_debug()
{
    if [[ -n ${BASH_COMP_DEBUG_FILE:-} ]]; then
        echo "$*" >> "${BASH_COMP_DEBUG_FILE}"
    fi
}

_shopctl_config_get()
{
    last_command="shopctl_config_get"

    command_aliases=()

    commands=()

    flags=()
    two_word_flags=()
    local_nonpersistent_flags=()
    flags_with_completion=()
    flags_completion=()

    flags+=("--key=")
    two_word_flags+=("--key")
    local_nonpersistent_flags+=("--key=")
    must_have_one_flag=()
    must_have_one_noun=()
    noun_aliases=()
}

_shopctl_config()
{
    last_command="shopctl_config"

    command_aliases=()

    commands=()
    commands+=("get")

    flags=()
    two_word_flags=()
    local_nonpersistent_flags=()
    flags_with_completion=()
    flags_completion=()

    must_have_one_flag=()
    must_have_one_noun=()
    noun_aliases=()
}

_shopctl_serve()
{
    last_command="shopctl_serve"

    command_aliases=()

    commands=()

    flags=()
    two_word_flags=()
    local_nonpersistent_flags=()
    flags_with_completion=()
    flags_completion=()

    flags+=("--port=")
    two_word_flags+=("--port")
    two_word_flags+=("-p")
    local_nonpersistent_flags+=("--port=")
    flags+=("--tls-cert=")
    two_word_flags+=("--tls-cert")
    must_have_one_flag=()
    must_have_one_noun=()
    noun_aliases=()
}

_shopctl_root_command()
{
    last_command="shopctl"

    command_aliases=()

    commands=()
    commands+=("config")
    commands+=("serve")
    commands+=("help")

    flags=()
    two_word_flags=()
    local_nonpersistent_flags=()
    flags_with_completion=()
    flags_completion=()

    flags+=("--config=")
    two_word_flags+=("--config")
    flags+=("--verbose")
    flags+=("-v")
    must_have_one_flag=()
    must_have_one_noun=()
    noun_aliases=()
}

complete -o default -F __start_shopctl shopctl
