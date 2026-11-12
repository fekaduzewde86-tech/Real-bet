import 'package:flutter/material.dart';
import 'package:supabase_flutter/supabase_flutter.dart';

void main() async {
  WidgetsFlutterBinding.ensureInitialized();

  runApp(const RealBetApp());
}

class RealBetApp extends StatelessWidget {
  const RealBetApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'REAL BET',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        primarySwatch: Colors.blue,
      ),
      home: const RealBetHome(),
    );
  }
}

class RealBetHome extends StatelessWidget {
  const RealBetHome({super.key});

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Real Bet - Sports & Keno'),
        backgroundColor: Colors.blueGrey,
      ),
      body: const Center(
        child: Text(
          'Welcome to Real Bet!',
          style: TextStyle(fontSize: 24, fontWeight: FontWeight.bold),
        ),
      ),
    );
  }
}
