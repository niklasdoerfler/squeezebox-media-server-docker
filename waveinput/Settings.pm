# WaveInput for Linux Plugin for SqueezeCenter

# Copyright (C) 2008 Bryan Alton and others
# All rights reserved.

# This program is free software; you can redistribute it and/or
# modify it under the same terms as Perl itself.

package Plugins::WaveInput::Settings;

use strict;
use base qw(Slim::Web::Settings);

use Slim::Utils::Log;
use Slim::Utils::Prefs;
use Slim::Player::Client;
use Slim::Utils::OSDetect;

my $prefs = preferences('plugin.waveinput');
my $log   = logger('plugin.waveinput');

my $osdetected = Slim::Utils::OSDetect::OS();


my %defaults = (
	pausestop  => 1,
);

$log->debug("Settings called");


sub new {
	my $class = shift;
	$log->debug("New Settings");
	$class->SUPER::new;
}

sub name {

# assumes at least SC 7.0
	if ( substr($::VERSION,0,3) lt 7.4 ) {
		return Slim::Web::HTTP::protectName('PLUGIN_WAVEINPUT');
	} else {
	    # $::noweb to detect TinySC or user with no web interface
	    if (!$::noweb) {
		return Slim::Web::HTTP::CSRF->protectName('PLUGIN_WAVEINPUT');
	    }
	}

}

sub page {


# assumes at least SC 7.0
	if ( substr($::VERSION,0,3) lt 7.4 ) {
		return Slim::Web::HTTP::protectURI('plugins/WaveInput/settings/basic.html');
	} else {
	    # $::noweb to detect TinySC or user with no web interface
	    if (!$::noweb) {
		return Slim::Web::HTTP::CSRF->protectURI('plugins/WaveInput/settings/basic.html');
	    }
	}

}

sub prefs {
	$log->debug("Prefs called");
	return ($prefs, qw( buffer_ms max_rate_ppm ));
}

sub handler {
	my ($class, $client, $params) = @_;
	$log->debug("Handler called");

	if ($params->{'saveSettings'}) {
		$prefs->set('pausestop', $params->{'pausestop'});
	}
	$params->{'prefs'}->{'pausestop'} = $prefs->get('pausestop');

	return $class->SUPER::handler( $client, $params );
}

# Empty means "use the container environment or the rtrelay default"
sub _intOrEmpty {
	my ($low, $high) = @_;
	return sub {
		my ($pref, $new) = @_;
		return 1 if !defined $new || $new eq '';
		return $new =~ /^\d+$/ && $new >= $low && $new <= $high;
	};
}

sub setDefaults {
	my $force = shift;

	foreach my $key (keys %defaults) {
		if (!defined($prefs->get($key)) || $force) {
			$log->debug("Missing pref value: Setting default value for $key: " . $defaults{$key});
			$prefs->set($key, $defaults{$key});
		}
	}
}

sub init {
	my $self = shift;
	$log->debug("Initializing settings");
	setDefaults(0);
	$prefs->setValidate({ validator => _intOrEmpty(0, 10000) }, 'buffer_ms');
	$prefs->setValidate({ validator => _intOrEmpty(0, 20000) }, 'max_rate_ppm');
}

1;
