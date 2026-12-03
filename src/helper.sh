    cd /opt/imp
    sudo install -o root -g root -m 755 scripts/imp-privileges /usr/local/sbin/imp-privileges
    echo 'pi ALL=(root) NOPASSWD: /usr/local/sbin/imp-privileges' | sudo tee /etc/sudoers.d/imp-privileges
    sudo chmod 440 /etc/sudoers.d/imp-privileges

