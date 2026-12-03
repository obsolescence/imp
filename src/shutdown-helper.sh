    sudo chown root:root /opt/imp/scripts/imp-poweroff
    sudo chmod 755 /opt/imp/scripts/imp-poweroff
    printf 'pi ALL=(root) NOPASSWD: /opt/imp/scripts/imp-poweroff\n' | sudo tee /etc/sudoers.d/imp-poweroff
    sudo chmod 440 /etc/sudoers.d/imp-poweroff
    sudo visudo -c

