import 'dart:async';
import 'dart:ui';
import 'package:flutter/material.dart';
import 'package:supabase_flutter/supabase_flutter.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:package_info_plus/package_info_plus.dart';

@pragma('vm:entry-point')
Future<void> _firebaseMessagingBackgroundHandler(RemoteMessage message) async {
  await Firebase.initializeApp();
}

void main() async {
  WidgetsFlutterBinding.ensureInitialized();
  
  await Supabase.initialize(
    url: 'YOUR_SUPABASE_URL',
    anonKey: 'YOUR_SUPABASE_ANON_KEY',
  );

  await Firebase.initializeApp();
  FirebaseMessaging.onBackgroundMessage(_firebaseMessagingBackgroundHandler);
  await FirebaseMessaging.instance.requestPermission(alert: true, badge: true, sound: true);
  await FirebaseMessaging.instance.subscribeToTopic('value_picks');

  FlutterError.onError = (FlutterErrorDetails details) {
    FlutterError.presentError(details);
    _logErrorToSupabase(details.exception, details.stack);
  };

  PlatformDispatcher.instance.onError = (error, stack) {
    _logErrorToSupabase(error, stack);
    return true;
  };

  runZonedGuarded(() {
    runApp(const RealBetApp());
  }, (error, stack) {
    _logErrorToSupabase(error, stack);
  });
}

Future<void> _logErrorToSupabase(dynamic error, StackTrace? stack) async {
  try {
    final info = await PackageInfo.fromPlatform();
    await Supabase.instance.client.from('error_logs').insert({
      'app_version': '${info.version}+${info.buildNumber}',
      'error_message': error.toString(),
      'stack_trace': stack?.toString() ?? 'No stack trace',
      'device_info': PlatformDispatcher.instance.defaultLocale.toString(),
    });
  } catch (_) {}
}

class RealBetApp extends StatelessWidget {
  const RealBetApp({Key? key}) : super(key: key);

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'REAL BET',
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: const Color(0xFF121212),
        primaryColor: const Color(0xFF00FF87),
      ),
      home: const Scaffold(
        body: Center(
          child: Text(
            'REAL BET Analytics Engine Active',
            style: TextStyle(color: Color(0xFF00FF87), fontSize: 18, fontWeight: FontWeight.bold),
          ),
        ),
      ),
    );
  }
}
